"""Live-only web source. The injected site codec owns all wire-format knowledge."""

import asyncio
import logging
import math
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from email.utils import parsedate_to_datetime
from typing import Literal, Protocol
from urllib.parse import urljoin

import httpx
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from fwd.domain.formatter import format_card, format_quote
from fwd.domain.models import (
    ImageAsset,
    MessageType,
    SessionStatus,
    SourceChannel,
    SourceType,
)
from fwd.ports.source_adapter import EditedMessage, IncomingMessage, SourceCallbacks

Frame = str | bytes
Kind = MessageType | Literal["QUOTE", "CARD", "FILE"]
_DELAYS = (2.0, 4.0, 8.0)


class _Private:
    def __repr__(self) -> str:
        return f"{type(self).__name__}(...)"


@dataclass(frozen=True, slots=True, repr=False, kw_only=True)
class Credentials(_Private):
    cookie: str | None = None
    bearer: str | None = None
    user_agent: str | None = None
    referer: str | None = None
    # Only these additional HTTPS origins may receive anti-hotlink headers.
    media_origins: tuple[str, ...] = ()
    login_urls: tuple[str, ...] = ()


class CredentialProvider(Protocol):
    async def __call__(self, channel: SourceChannel) -> Credentials: ...


class HttpMediaFetcher(Protocol):
    async def fetch_http(
        self,
        url: str,
        *,
        referer: str | None = None,
        cookie: str | None = None,
        user_agent: str | None = None,
    ) -> ImageAsset: ...


class SequenceAllocator(Protocol):
    async def sequence_for(self, *, source_id: str, occurrence_key: str) -> int: ...


@dataclass(frozen=True, slots=True, repr=False, kw_only=True)
class Snapshot(_Private):
    """Complete upstream revision. An explicit empty image tuple means no images."""

    msg_type: Kind
    raw_text: str
    images: tuple[str, ...]
    sender_id: str
    sender_name: str
    quoted_text: str | None = None
    card_title: str | None = None
    card_summary: str | None = None
    card_link: str | None = None


@dataclass(frozen=True, slots=True, repr=False, kw_only=True)
class TextPatch(_Private):
    base_revision_ms: int
    raw_text: str


@dataclass(frozen=True, slots=True, repr=False, kw_only=True)
class Event(_Private):
    action: Literal["message", "edit", "recall"]
    timestamp_ms: int
    native_id: str | None = None
    sequence: int | None = None
    occurrence_key: str | None = None
    content: Snapshot | TextPatch | None = None


@dataclass(frozen=True, slots=True, repr=False, kw_only=True)
class Batch(_Private):
    """Decode the bounded envelope first, defer each record's parsing to its callable.

    edge/ready certify an authenticated live boundary; their records are history.
    live contains only subsequent changes; control contains no business events.
    """

    kind: Literal["edge", "ready", "live", "control", "snapshot", "expired"]
    records: Sequence[Callable[[], Event]] = ()
    cursor: str | None = None


@dataclass(frozen=True, slots=True, repr=False, kw_only=True)
class PollRequest(_Private):
    url: str
    method: Literal["GET", "POST"] = "GET"
    body: bytes | None = None
    content_type: str | None = None


@dataclass(frozen=True, slots=True, repr=False, kw_only=True)
class Subscription(_Private):
    url: str
    frame: Frame | None = None


class SiteProtocol(Protocol):
    def poll_request(
        self,
        channel: SourceChannel,
        *,
        cursor: str | None,
        establish_live_edge: bool,
    ) -> PollRequest: ...
    def parse_poll(self, response: httpx.Response) -> Batch: ...
    def subscription(self, channel: SourceChannel) -> Subscription: ...
    def parse_frame(self, frame: Frame) -> Batch: ...


class WebSocket(Protocol):
    async def send(self, message: Frame) -> None: ...
    async def recv(self) -> Frame: ...
    async def ping(self) -> Awaitable[float]: ...
    async def close(self) -> None: ...


class WSConnector(Protocol):
    """Return a newly owned socket for one hop; expose handshake errors as InvalidStatus."""

    async def __call__(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        max_size: int,
        max_queue: int,
    ) -> WebSocket: ...


@dataclass(frozen=True, slots=True, repr=False, kw_only=True)
class SessionChange(_Private):
    source_id: str
    to_status: SessionStatus
    reason: str
    occurred_at_ms: int


class SourceError(Exception):
    """Safe public startup error."""


class _Fault(Exception):
    def __init__(self, reason: str, delay: float = 0.0) -> None:
        self.reason = reason
        self.delay = delay
        super().__init__(reason)


class _OneHop(connect):
    def process_redirect(self, exc: Exception) -> Exception:
        return exc


async def _connect(
    url: str,
    *,
    headers: Mapping[str, str],
    max_size: int,
    max_queue: int,
) -> WebSocket:
    # Library callbacks can outlive a request context. Use a private wire logger too.
    logger = logging.Logger("private-web-source")
    logger.disabled = True
    return await _OneHop(
        url,
        additional_headers=headers,
        max_size=max_size,
        max_queue=max_queue,
        ping_interval=None,
        compression=None,
        logger=logger,
        proxy=None,
    )


@contextmanager
def _private_wire() -> Iterator[None]:
    active = ContextVar("private_source_transport", default=False)
    token = active.set(True)

    def visible(record: logging.LogRecord) -> bool:
        return not active.get()

    names = (
        "httpx",
        "http.cookiejar",
        "httpcore.connection",
        "httpcore.http11",
        "httpcore.http2",
        "httpcore.proxy",
        "httpcore.socks",
        "websockets.client",
    )
    loggers = [logging.getLogger(name) for name in names]
    for logger in loggers:
        logger.addFilter(visible)
    try:
        yield
    finally:
        active.reset(token)
        for logger in loggers:
            logger.removeFilter(visible)


def _origin(url: str, scheme: str) -> tuple[str, int]:
    parsed = httpx.URL(url)
    if (
        parsed.scheme != scheme
        or not parsed.host
        or parsed.userinfo
        or parsed.fragment
        or "\\" in url
        or any(ord(c) < 33 for c in url)
    ):
        raise _Fault("untrusted_endpoint")
    return parsed.host, 443 if parsed.port is None else parsed.port


def _status(code: int, retry_after: str, now: int, budget: float) -> None:
    if code == 429:
        try:
            value = retry_after.strip()
            if value.lstrip("-").isascii() and value.lstrip("-").isdecimal():
                delay = float(value)
            else:
                delay = parsedate_to_datetime(value).timestamp() - now / 1000
        except (ValueError, TypeError, OSError, OverflowError):
            raise _Fault("invalid_retry_after") from None
        if delay > budget:
            raise _Fault("rate_limit_budget")
        raise _Fault("rate_limited", max(0.0, delay))
    if code == 401:
        raise _Fault("session_expired")
    if code == 403:
        raise _Fault("permission_denied")
    if 500 <= code < 600:
        raise _Fault("disconnected")
    if not 200 <= code < 300:
        raise _Fault("request_rejected")


@dataclass(frozen=True, slots=True, repr=False)
class _Revision(_Private):
    at: int
    snapshot: Snapshot
    assets: tuple[ImageAsset, ...]


async def _finish_owned(operation: Awaitable[None]) -> None:
    """A cancellation during transport shutdown must still release the resource."""
    closing = asyncio.ensure_future(operation)
    try:
        await asyncio.shield(closing)
    except asyncio.CancelledError:
        await asyncio.gather(closing, return_exceptions=True)
        raise


class NicheWebApiSource(_Private):
    def __init__(
        self,
        *,
        mode: Literal["http", "ws"],
        site: SiteProtocol,
        media: HttpMediaFetcher,
        report_state: Callable[[SessionChange], Awaitable[None]],
        credentials: CredentialProvider,
        sequences: SequenceAllocator | None = None,
        http_client: httpx.AsyncClient | None = None,
        ws_connect: WSConnector | None = None,
        max_response_bytes: int = 1024 * 1024,
        max_frame_bytes: int = 1024 * 1024,
        max_batch_events: int = 256,
        max_retry_after_s: float = 60.0,
        clock_ms: Callable[[], int] = lambda: time.time_ns() // 1_000_000,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if mode not in ("http", "ws"):
            raise ValueError("invalid source mode")
        if any(
            type(n) is not int or n <= 0
            for n in (
                max_response_bytes,
                max_frame_bytes,
                max_batch_events,
            )
        ):
            raise ValueError("invalid size limit")
        if type(max_retry_after_s) not in (int, float) or not 0 < max_retry_after_s < math.inf:
            raise ValueError("invalid rate limit budget")
        self.mode = mode
        self.site, self.media, self.credentials = site, media, credentials
        self._report, self._clock, self._sleep = report_state, clock_ms, sleep
        self._sequences, self._borrowed = sequences, http_client
        self._connect: WSConnector = ws_connect or _connect
        self._max_body, self._max_frame = max_response_bytes, max_frame_bytes
        self._max_batch, self._budget = max_batch_events, max_retry_after_s
        self._task: asyncio.Task[None] | None = None
        self._client: httpx.AsyncClient | None = None
        self._socket: WebSocket | None = None
        self._heartbeat: asyncio.Task[None] | None = None
        self._revisions: OrderedDict[str, _Revision] = OrderedDict()

    async def start(self, channel: SourceChannel, callbacks: SourceCallbacks) -> None:
        if channel.source_type != SourceType.NICHE_WEB_API:
            raise ValueError("unexpected source type")
        if self._task is not None and not self._task.done():
            raise SourceError("source already running")
        if type(channel.heartbeat_interval_sec) is not int or channel.heartbeat_interval_sec <= 0:
            raise ValueError("invalid heartbeat interval")
        self._channel, self._callbacks = channel, callbacks
        ready: asyncio.Future[str | None] = asyncio.get_running_loop().create_future()
        task = self._task = asyncio.create_task(self._run(ready))

        # stop() can cancel the owner before its coroutine enters its finally.
        def finished(_: asyncio.Task[None]) -> None:
            if not ready.done():
                ready.set_result("source_stopped")

        task.add_done_callback(finished)
        try:
            result = await asyncio.shield(ready)
            if result is not None:
                await task
                raise SourceError(result)
        except asyncio.CancelledError:
            await self._join(task)
            raise

    @staticmethod
    async def _join(task: asyncio.Task[None]) -> None:
        if not task.done() and not task.cancelling():
            task.cancel()
        await asyncio.shield(asyncio.gather(task, return_exceptions=True))

    async def stop(self) -> None:
        if self._task is not None:
            await self._join(self._task)

    async def _state(self, status: SessionStatus, reason: str) -> None:
        await self._report(
            SessionChange(
                source_id=self._channel.source_id,
                to_status=status,
                reason=reason,
                occurred_at_ms=self._clock(),
            )
        )

    async def _run(self, ready: asyncio.Future[str | None]) -> None:
        reason = "source_stopped"
        try:
            if self.mode == "http":
                self._client = self._borrowed or httpx.AsyncClient(trust_env=False)
            try:
                reason = await self._listen(ready)
                await self._state(SessionStatus.OFFLINE_ALERTED, reason)
            finally:
                try:
                    await _finish_owned(self._disconnect())
                finally:
                    if self._client is not None and self._borrowed is None:
                        with _private_wire():
                            await _finish_owned(self._client.aclose())
                    self._client = None
        except Exception:
            reason = "source_service_failed"
        finally:
            if not ready.done():
                ready.set_result(reason)

    async def _listen(self, ready: asyncio.Future[str | None]) -> str:
        opening, retries, invalid = True, 0, 0
        limited_wait = 0.0
        while True:
            try:
                if opening:
                    self._auth = await self.credentials(self._channel)
                    self._cursor: str | None = None
                    if self.mode == "http":
                        batch = await self._poll(edge=True)
                        if batch.kind != "edge" or batch.cursor is None:
                            return "live_edge_unproven"
                        self._cursor = batch.cursor
                    else:
                        await self._subscribe()
                    await self._state(SessionStatus.ONLINE, "live_ready")
                    if not ready.done():
                        ready.set_result(None)
                    opening, retries, invalid = False, 0, 0
                    limited_wait = 0.0
                batch = await self._poll(edge=False) if self.mode == "http" else await self._frame()
                if batch.kind == "control" and self.mode == "ws" and not batch.records:
                    invalid = 0
                    continue
                if batch.kind != "live" or (self.mode == "http" and batch.cursor is None):
                    raise _Fault("invalid_protocol")
                events = [decode() for decode in batch.records]
                for event in events:
                    self._validate(event)
                for event in events:
                    await self._dispatch(event)
                self._cursor, invalid = batch.cursor, 0
                limited_wait = 0.0
                if self.mode == "http" and not events:
                    await self._sleep(1.0)
                # Buffered mocks and some codecs may complete without yielding.
                await asyncio.sleep(0)
                continue
            except _Fault as exc:
                reason, delay = exc.reason, exc.delay
            except ConnectionClosed as exc:
                codes = {close.code for close in (exc.sent, exc.rcvd) if close is not None}
                reason = "invalid_protocol" if codes & {1002, 1007, 1009} else "disconnected"
                delay = 0.0
            except (OSError, httpx.TransportError):
                reason, delay = "disconnected", 0.0
            except Exception:
                reason, delay = "invalid_protocol", 0.0
            if reason == "rate_limited":
                limited_wait += delay
                if limited_wait > self._budget:
                    return "rate_limit_budget"
                await self._sleep(delay)
                await asyncio.sleep(0)
                continue
            if reason == "invalid_protocol" and not opening:
                invalid += 1
                if invalid < 3:
                    await self._sleep(1.0)
                    continue
            if reason != "disconnected":
                return reason
            await self._disconnect()
            if retries == len(_DELAYS):
                return "reconnect_exhausted"
            if retries == 0:
                await self._state(SessionStatus.RECONNECTING, reason)
            await self._sleep(_DELAYS[retries])
            opening, retries = True, retries + 1

    async def _disconnect(self) -> None:
        self._revisions.clear()
        if self._heartbeat is not None:
            await self._join(self._heartbeat)
            self._heartbeat = None
        if self._socket is not None:
            socket, self._socket = self._socket, None
            with _private_wire():
                await _finish_owned(socket.close())

    def _trusted(self, url: str) -> None:
        endpoint = self._channel.target_endpoint
        scheme = "https" if self.mode == "http" else "wss"
        if _origin(url, scheme) != _origin(endpoint, httpx.URL(endpoint).scheme):
            raise _Fault("untrusted_endpoint")
        if httpx.URL(endpoint).scheme not in ("https", "wss"):
            raise _Fault("untrusted_endpoint")

    def _headers(self) -> dict[str, str]:
        auth = self._auth
        return {
            k: v
            for k, v in (
                ("Cookie", auth.cookie),
                ("User-Agent", auth.user_agent),
                ("Authorization", f"Bearer {auth.bearer}" if auth.bearer else None),
            )
            if v
        }

    def _redirect(self, url: str, location: str) -> str:
        if not location:
            raise _Fault("invalid_redirect")
        target = urljoin(url, location)
        if target in self._auth.login_urls:
            raise _Fault("session_expired")
        self._trusted(target)
        return target

    def _batch(self, batch: Batch) -> Batch:
        if batch.kind == "expired":
            raise _Fault("session_expired")
        if len(batch.records) > self._max_batch or (
            batch.cursor is not None and not isinstance(batch.cursor, str)
        ):
            raise _Fault("invalid_protocol")
        return batch

    async def _poll(self, *, edge: bool) -> Batch:
        with _private_wire():
            return await self._request(edge)

    async def _request(self, edge: bool) -> Batch:
        assert self._client is not None
        spec = self.site.poll_request(self._channel, cursor=self._cursor, establish_live_edge=edge)
        url, method, body = spec.url, spec.method, spec.body
        for _ in range(6):
            self._trusted(url)
            headers = self._headers() | {"Accept-Encoding": "identity"}
            if body is not None and spec.content_type:
                headers["Content-Type"] = spec.content_type
            req = httpx.Request(method, url, headers=headers, content=body)
            async with asyncio.timeout(30):
                res = await self._client.send(req, stream=True, follow_redirects=False, auth=None)
                try:
                    if res.status_code in (301, 302, 303, 307, 308):
                        url = self._redirect(url, res.headers.get("location", ""))
                        if res.status_code in (301, 302, 303):
                            method, body = "GET", None
                        continue
                    _status(
                        res.status_code,
                        res.headers.get("retry-after", "1"),
                        self._clock(),
                        self._budget,
                    )
                    if res.headers.get("content-encoding", "identity").lower() != "identity":
                        raise _Fault("invalid_protocol")
                    if int(res.headers.get("content-length", "0")) > self._max_body:
                        raise _Fault("invalid_protocol")
                    if res.is_stream_consumed:
                        data = res.content
                    else:
                        buf = bytearray()
                        async for chunk in res.aiter_raw():
                            if len(buf) + len(chunk) > self._max_body:
                                raise _Fault("invalid_protocol")
                            buf.extend(chunk)
                        data = bytes(buf)
                    if len(data) > self._max_body:
                        raise _Fault("invalid_protocol")
                    bounded = httpx.Response(
                        res.status_code, headers=res.headers, content=data, request=req
                    )
                    return self._batch(self.site.parse_poll(bounded))
                finally:
                    await res.aclose()
        raise _Fault("invalid_redirect")

    async def _subscribe(self) -> None:
        sub = self.site.subscription(self._channel)
        url = sub.url
        for _ in range(6):
            self._trusted(url)
            try:
                with _private_wire():
                    self._socket = await self._connect(
                        url, headers=self._headers(), max_size=self._max_frame, max_queue=16
                    )
                break
            except InvalidStatus as exc:
                status, headers = exc.response.status_code, exc.response.headers
            if status in (301, 302, 303, 307, 308):
                url = self._redirect(url, headers.get("Location", ""))
            else:
                _status(status, headers.get("Retry-After", "1"), self._clock(), self._budget)
        else:
            raise _Fault("invalid_redirect")
        assert self._socket is not None
        async with asyncio.timeout(30):
            if sub.frame is not None:
                with _private_wire():
                    await self._socket.send(sub.frame)
            while True:
                batch = await self._frame()
                if batch.kind == "ready":
                    break
                if batch.kind not in ("control", "snapshot"):
                    raise _Fault("subscription_unproven")
        self._heartbeat = asyncio.create_task(self._keepalive(self._socket))

    async def _keepalive(self, socket: WebSocket) -> None:
        interval = self._channel.heartbeat_interval_sec
        try:
            while True:
                await self._sleep(interval)
                async with asyncio.timeout(interval):
                    with _private_wire():
                        await (await socket.ping())
                await asyncio.sleep(0)
        except Exception:
            pass
        raise _Fault("disconnected")

    async def _frame(self) -> Batch:
        with _private_wire():
            return await self._read_frame()

    async def _read_frame(self) -> Batch:
        assert self._socket is not None
        if self._heartbeat is None:
            frame = await self._socket.recv()
        else:
            reader = asyncio.create_task(self._socket.recv())
            try:
                await asyncio.wait((reader, self._heartbeat), return_when=asyncio.FIRST_COMPLETED)
                if self._heartbeat.done():
                    self._heartbeat.result()
                frame = reader.result()
            finally:
                if not reader.done():
                    reader.cancel()
                await asyncio.gather(reader, return_exceptions=True)
        size = len(frame.encode() if isinstance(frame, str) else frame)
        if size > self._max_frame:
            raise _Fault("invalid_protocol")
        return self._batch(self.site.parse_frame(frame))

    def _validate(self, event: Event) -> None:
        if event.native_id is not None and not isinstance(event.native_id, str):
            raise _Fault("invalid_protocol")
        if type(event.timestamp_ms) is not int or event.timestamp_ms < 0:
            raise _Fault("invalid_protocol")
        if event.action not in ("message", "edit", "recall"):
            raise _Fault("invalid_protocol")
        if event.action != "message" and not event.native_id:
            raise _Fault("invalid_protocol")
        if event.action == "recall":
            if event.content is not None:
                raise _Fault("invalid_protocol")
            return
        if isinstance(event.content, TextPatch) and event.action == "edit":
            if (
                type(event.content.base_revision_ms) is not int
                or event.content.base_revision_ms < 0
                or not isinstance(event.content.raw_text, str)
            ):
                raise _Fault("invalid_protocol")
            return
        if not isinstance(event.content, Snapshot):
            raise _Fault("invalid_protocol")
        snap = event.content
        if not isinstance(snap.msg_type, MessageType) and snap.msg_type not in (
            "QUOTE",
            "CARD",
            "FILE",
        ):
            raise _Fault("invalid_protocol")
        if (
            not isinstance(snap.images, tuple)
            or not all(
                isinstance(field, str)
                for field in (snap.raw_text, snap.sender_id, snap.sender_name)
            )
            or not all(
                field is None or isinstance(field, str)
                for field in (snap.quoted_text, snap.card_title, snap.card_summary, snap.card_link)
            )
        ):
            raise _Fault("invalid_protocol")
        if (snap.msg_type in (MessageType.IMAGE, MessageType.MIXED)) != bool(snap.images):
            raise _Fault("invalid_protocol")
        for url in snap.images:
            scheme = httpx.URL(url).scheme
            if scheme not in ("http", "https"):
                raise _Fault("invalid_protocol")
            _origin(url, scheme)
        if not event.native_id:
            if event.sequence is None:
                if not (self._sequences and event.occurrence_key):
                    raise _Fault("invalid_protocol")
            elif type(event.sequence) is not int or event.sequence < 0:
                raise _Fault("invalid_protocol")

    async def _uid(self, event: Event) -> str:
        source = self._channel.source_id
        if event.native_id:
            return f"{source}:{event.native_id}"
        seq = event.sequence
        if seq is None:
            assert self._sequences is not None and event.occurrence_key
            seq = await self._sequences.sequence_for(
                source_id=source, occurrence_key=event.occurrence_key
            )
        if type(seq) is not int or seq < 0:
            raise _Fault("invalid_protocol")
        return f"{source}:seq:{seq}"

    async def _assets(self, snapshot: Snapshot) -> tuple[ImageAsset, ...]:
        assets = []
        auth = self._auth
        endpoint = self._channel.target_endpoint
        allowed = {_origin(endpoint, httpx.URL(endpoint).scheme)}
        allowed.update(_origin(origin, "https") for origin in auth.media_origins)
        for url in snapshot.images:
            approved = httpx.URL(url).scheme == "https" and _origin(url, "https") in allowed
            assets.append(
                await self.media.fetch_http(
                    url,
                    cookie=auth.cookie if approved else None,
                    referer=auth.referer if approved else None,
                    user_agent=auth.user_agent if approved else None,
                )
            )
        return tuple(assets)

    async def _deliver(self, call: Callable[[], Awaitable[None]]) -> None:
        # The same materialized event (including UID and downloaded assets) is
        # retried before another record can run or its page can be acknowledged.
        async def invoke() -> None:
            await call()

        attempt = 0
        while True:
            callback = asyncio.create_task(invoke())
            try:
                await asyncio.shield(callback)
                return
            except asyncio.CancelledError:
                await asyncio.gather(callback, return_exceptions=True)
                raise
            except Exception:
                pass
            await self._sleep(_DELAYS[attempt])
            attempt = min(attempt + 1, len(_DELAYS) - 1)

    async def _dispatch(self, event: Event) -> None:
        source, native = self._channel.source_id, event.native_id
        if event.action == "recall":
            assert native is not None
            await self._deliver(
                lambda: self._callbacks.on_recall(
                    source_id=source, native_msg_id=native, updated_at_ms=event.timestamp_ms
                )
            )
            self._revisions.pop(native, None)
            return
        content = event.content
        previous = self._revisions.get(native) if native else None
        if event.action == "message" and previous is not None:
            return
        if event.action == "edit" and previous and event.timestamp_ms < previous.at:
            return
        if isinstance(content, TextPatch):
            if (
                previous
                and event.timestamp_ms == previous.at
                and previous.snapshot.raw_text == content.raw_text
            ):
                return
            if (
                not previous
                or previous.at != content.base_revision_ms
                or previous.snapshot.msg_type
                not in (MessageType.MIXED, MessageType.TEXT, MessageType.LINK, "QUOTE")
            ):
                raise _Fault("invalid_protocol")
            snapshot = replace(previous.snapshot, raw_text=content.raw_text)
            assets = previous.assets
        else:
            assert isinstance(content, Snapshot)
            snapshot = content
            if previous and previous.snapshot.images == snapshot.images:
                assets = previous.assets
            else:
                assets = await self._assets(snapshot)
        kind, text = snapshot.msg_type, snapshot.raw_text
        if event.action == "message":
            message = IncomingMessage(
                source_id=source,
                native_msg_id=native,
                msg_uid=await self._uid(event),
                source_created_ms=event.timestamp_ms,
                msg_type=kind,
                raw_text=text,
                image_assets=assets,
                sender_id=snapshot.sender_id,
                sender_name=snapshot.sender_name,
                quoted_text=snapshot.quoted_text,
                card_title=snapshot.card_title,
                card_summary=snapshot.card_summary,
                card_link=snapshot.card_link,
            )
            await self._deliver(lambda: self._callbacks.on_message(message))
        else:
            assert native is not None
            if kind == "QUOTE":
                kind, text = MessageType.QUOTE_DOWNGRADED, format_quote(snapshot.quoted_text, text)
            elif kind == "CARD":
                formatted = format_card(
                    snapshot.card_title, snapshot.card_summary, snapshot.card_link
                )
                if formatted is None:
                    raise _Fault("invalid_protocol")
                kind, text = MessageType.CARD_DOWNGRADED, formatted
            elif kind == "FILE":
                raise _Fault("invalid_protocol")
            edit = EditedMessage(
                source_id=source,
                native_msg_id=native,
                updated_at_ms=event.timestamp_ms,
                sender_id=snapshot.sender_id,
                sender_name=snapshot.sender_name,
                msg_type=kind,
                raw_text=text,
                image_assets=assets,
            )
            await self._deliver(lambda: self._callbacks.on_edit(edit))
        if native:
            self._revisions[native] = _Revision(event.timestamp_ms, snapshot, assets)
            self._revisions.move_to_end(native)
            if len(self._revisions) > 1024:
                self._revisions.popitem(last=False)
