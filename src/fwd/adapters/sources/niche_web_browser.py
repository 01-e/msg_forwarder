"""Live-only browser source. Trusted site code certifies DOM events and the live edge."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import math
import secrets
import threading
import time
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from functools import wraps
from importlib import import_module
from pathlib import Path
from typing import TYPE_CHECKING, Literal, ParamSpec, Protocol, TypeVar
from urllib.parse import urlsplit

from fwd.domain.models import (
    ImageAsset,
    MessageType,
    SessionStatus,
    SourceChannel,
    SourceType,
)
from fwd.ports.source_adapter import EditedMessage, IncomingMessage, SourceCallbacks

if TYPE_CHECKING:
    from playwright.async_api import BrowserContext, ElementHandle, Page, Playwright

_psutil = import_module("psutil")
_DELAYS = (2.0, 4.0, 8.0)
_profiles: set[Path] = set()
_profile_lock = threading.Lock()
_P = ParamSpec("_P")
_T = TypeVar("_T")
LoginState = Literal["authenticated", "expired", "unknown"]
_Ready = asyncio.Future[str | asyncio.CancelledError | None]


class SourceError(Exception):
    """Public errors contain only fixed local reason codes."""


class _Disconnected(Exception):
    pass


def _private_io(
    fn: Callable[_P, Awaitable[_T]],
) -> Callable[_P, Coroutine[object, object, _T]]:
    """Keep driver exceptions (including their implicit context) inside the boundary."""

    @wraps(fn)
    async def safe(*args: _P.args, **kwargs: _P.kwargs) -> _T:
        try:
            return await fn(*args, **kwargs)
        except Exception:
            pass
        raise _Disconnected("browser_io_failed")

    return safe


class _Private:
    def __repr__(self) -> str:
        return f"<{type(self).__name__}>"


class _PrivatePort(Protocol):
    def __repr__(self) -> str:
        return f"<{type(self).__name__}>"


@dataclass(frozen=True, slots=True, repr=False)
class RootProcess(_Private):
    pid: int
    create_time: float


@dataclass(frozen=True, slots=True, repr=False)
class SessionChange(_Private):
    source_id: str
    to_status: SessionStatus
    reason: str
    occurred_at_ms: int


@dataclass(frozen=True, slots=True, repr=False, kw_only=True)
class DOMImage(_Private):
    url: str
    mode: Literal["http", "fetch", "screenshot"] = "http"
    # The site must bind a screenshot to the image occurrence, not a recycled row.
    element: ElementHandle | None = None


@dataclass(frozen=True, slots=True, repr=False, kw_only=True)
class Snapshot(_Private):
    msg_type: MessageType
    raw_text: str
    sender_id: str
    sender_name: str
    images: tuple[DOMImage, ...]


@dataclass(frozen=True, slots=True, repr=False, kw_only=True)
class NewMessage(_Private):
    content: Snapshot
    source_created_ms: int
    native_msg_id: str | None = None
    sequence: int | None = None
    occurrence_key: str | None = None


@dataclass(frozen=True, slots=True, repr=False, kw_only=True)
class TextEdit(_Private):
    """A text-only change with a verifiable base. All other fields are retained."""

    base_revision_ms: int
    raw_text: str


@dataclass(frozen=True, slots=True, repr=False, kw_only=True)
class Edit(_Private):
    native_msg_id: str
    updated_at_ms: int
    content: Snapshot | TextEdit


@dataclass(frozen=True, slots=True, repr=False, kw_only=True)
class Recall(_Private):
    """Only an explicit upstream tombstone may be represented by this event."""

    native_msg_id: str
    updated_at_ms: int


@dataclass(frozen=True, slots=True, repr=False)
class DomBatch(_Private):
    events: tuple[NewMessage | Edit | Recall, ...] = ()
    container_present: bool = True


class LiveObservation(_PrivatePort, Protocol):
    async def poll(self) -> DomBatch:
        """Drain already buffered certified events in order; empty is a healthy poll.

        Container replacement/loss returns container_present=False. Scrolling,
        recycling and historical remounts produce no business events.
        """
        ...

    async def close(self) -> None: ...


class SiteDOM(_PrivatePort, Protocol):
    async def login_state(self, page: Page) -> LoginState: ...

    async def establish_live_edge(self, page: Page) -> LiveObservation | None:
        """In one page turn mark existing history and install the incremental observer.

        Return None if the target container is absent. A mounted empty container
        returns an observation. No records from before the boundary may be emitted.
        """
        ...


class BrowserSession(_PrivatePort, Protocol):
    async def start(self) -> None: ...
    async def root_process(self) -> RootProcess: ...
    async def navigate(self, url: str) -> Page: ...
    async def close(self) -> bool: ...


class BrowserSessionFactory(_PrivatePort, Protocol):
    def create(self, directory: Path) -> BrowserSession:
        """Return an unstarted handle; start() owns all resource acquisition."""
        ...


class ContextMemoryProbe(_PrivatePort, Protocol):
    async def rss(self, root: RootProcess) -> int: ...


class BrowserMedia(_PrivatePort, Protocol):
    async def fetch_http(
        self,
        url: str,
        *,
        referer: str | None = None,
        cookie: str | None = None,
        user_agent: str | None = None,
    ) -> ImageAsset: ...

    async def from_browser(
        self,
        *,
        orig_url: str,
        data: bytes | Callable[[], Awaitable[bytes]],
    ) -> ImageAsset: ...


class SequenceAllocator(_PrivatePort, Protocol):
    async def sequence_for(self, *, source_id: str, occurrence_key: str) -> int: ...


def _find_root(directory: Path, tag: str) -> RootProcess | None:
    matches = []
    for proc in _psutil.Process().children(recursive=True):
        try:
            args = proc.cmdline()
            if tag not in args or any(arg.startswith("--type=") for arg in args):
                continue
            if any(
                Path(arg.removeprefix("--user-data-dir=")).resolve() == directory
                for arg in args
                if arg.startswith("--user-data-dir=")
            ):
                matches.append(RootProcess(proc.pid, proc.create_time()))
        except _psutil.NoSuchProcess:
            continue
    if len(matches) > 1:
        raise SourceError("ambiguous_browser_root")
    return matches[0] if matches else None


def _exited(root: RootProcess) -> bool:
    try:
        return bool(_psutil.Process(root.pid).create_time() != root.create_time)
    except _psutil.NoSuchProcess:
        return True


class PsutilMemoryProbe(_Private):
    @staticmethod
    def _measure(root: RootProcess) -> int:
        proc = _psutil.Process(root.pid)
        if proc.create_time() != root.create_time:
            raise SourceError("stale_browser_root")
        sizes: dict[tuple[int, float], int] = {}
        for child in (proc, *proc.children(recursive=True)):
            identity = child.pid, child.create_time()
            if identity not in sizes:
                sizes[identity] = child.memory_info().rss
                if not child.is_running():
                    raise SourceError("unstable_browser_tree")
        if not proc.is_running():
            raise SourceError("stale_browser_root")
        return sum(sizes.values())

    @_private_io
    async def rss(self, root: RootProcess) -> int:
        return await asyncio.to_thread(self._measure, root)


class PlaywrightSession(_Private):
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self._tag = "--fwd-session=" + secrets.token_hex(16)
        self._driver: Playwright | None = None
        self._context: BrowserContext | None = None
        self._driver_start: asyncio.Task[Playwright] | None = None
        self._launch: asyncio.Task[BrowserContext] | None = None
        self._root: RootProcess | None = None

    @_private_io
    async def start(self) -> None:
        from playwright.async_api import async_playwright

        self._driver_start = asyncio.create_task(async_playwright().start())
        self._driver = await asyncio.shield(self._driver_start)
        self._launch = asyncio.create_task(
            self._driver.chromium.launch_persistent_context(
                self.directory, headless=True, locale="zh-CN", args=[self._tag]
            )
        )
        self._context = await asyncio.shield(self._launch)
        await self.root_process()

    @_private_io
    async def root_process(self) -> RootProcess:
        if self._root is None:
            self._root = await asyncio.to_thread(_find_root, self.directory, self._tag)
        if self._root is None:
            raise SourceError("browser_root_unavailable")
        return self._root

    @_private_io
    async def navigate(self, url: str) -> Page:
        assert self._context is not None
        pages = self._context.pages
        page = pages[0] if pages else await self._context.new_page()
        await page.goto(url, wait_until="domcontentloaded")
        return page

    @_private_io
    async def close(self) -> bool:
        # A caller can cancel either handshake before start() receives its result.
        no_root_before_shutdown = False
        try:
            if self._driver is None and self._driver_start is not None:
                self._driver = await asyncio.shield(self._driver_start)
            if self._launch is not None and self._context is None:
                try:
                    self._context = await asyncio.shield(self._launch)
                except Exception:
                    pass
            if self._launch is not None and self._root is None:
                self._root = await asyncio.to_thread(
                    _find_root, self.directory, self._tag
                )
                no_root_before_shutdown = self._root is None
        except Exception:
            pass
        finally:
            try:
                if self._context is not None:
                    await self._context.close()
            except Exception:
                # A crashed context can already be closed. The root exit check
                # below is decisive after we have stopped the owning driver.
                pass
            finally:
                if self._driver is not None:
                    await self._driver.stop()
        if self._root is not None:
            return await asyncio.to_thread(_exited, self._root)
        return self._launch is None or (
            self._context is None
            and no_root_before_shutdown
            and await asyncio.to_thread(_find_root, self.directory, self._tag) is None
        )


class PlaywrightSessionFactory(_Private):
    def create(self, directory: Path) -> BrowserSession:
        return PlaywrightSession(directory)


def _origin(url: str) -> tuple[str, str, int]:
    if not isinstance(url, str) or any(
        c == "\\" or c.isspace() or not c.isprintable() for c in url
    ):
        raise SourceError("invalid_url")
    try:
        parts = urlsplit(url)
        if (
            parts.scheme in ("http", "https")
            and parts.hostname
            and parts.username is None
        ):
            port = parts.port
            return (
                parts.scheme,
                parts.hostname,
                port if port is not None else (443 if parts.scheme == "https" else 80),
            )
    except ValueError:
        pass
    raise SourceError("invalid_url")


# Only the current document can supply credentials. Refuse redirects before
# sending another request, and bound the body before serializing it across CDP.
_FETCH = """async ({url, pageOrigin, credentials}) => {
    if (location.origin !== pageOrigin) throw Error();
    const response = await fetch(url, {credentials, redirect: "error",
        referrerPolicy: credentials === "omit" ? "no-referrer" : "strict-origin-when-cross-origin"});
    if (!response.ok || !response.body) throw Error();
    const reader = response.body.getReader();
    const chunks = [];
    let size = 0;
    try {
        while (true) {
            const {value, done} = await reader.read();
            if (done) break;
            size += value.length;
            if (size > 32 * 1024 * 1024) throw Error();
            for (let i = 0; i < value.length; i += 16384) {
                chunks.push(String.fromCharCode(...value.subarray(i, i + 16384)));
            }
        }
        return btoa(chunks.join(""));
    } finally { await reader.cancel(); }
}"""


def _timestamp(value: object) -> bool:
    return type(value) is int and value >= 0


def _private_media_url(url: str) -> str:
    # Task 18 hashes fragment-bearing locators for diagnostics and cached metadata.
    # Fragments never enter the HTTP request target. Keep existing image fragments.
    return url if urlsplit(url).fragment else url.rstrip("#") + "#fwd-private"


def _valid_snapshot(snap: Snapshot) -> bool:
    return (
        isinstance(snap.msg_type, MessageType)
        and all(
            isinstance(v, str)
            for v in (snap.raw_text, snap.sender_id, snap.sender_name)
        )
        and isinstance(snap.images, tuple)
        and all(isinstance(i, DOMImage) and isinstance(i.url, str) for i in snap.images)
        and bool(snap.images)
        == (snap.msg_type in (MessageType.IMAGE, MessageType.MIXED))
    )


@dataclass(slots=True, repr=False)
class _Revision(_Private):
    at: int
    kind: MessageType
    sender_id: str
    sender_name: str
    assets: tuple[ImageAsset, ...]


async def _finish(operation: Awaitable[_T]) -> _T:
    task = asyncio.ensure_future(operation)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.gather(task, return_exceptions=True)
        raise


class _End(Exception):
    """A local fixed reason code ending the current listener."""


class NicheWebBrowserSource(_Private):
    def __init__(
        self,
        *,
        site: SiteDOM,
        media: BrowserMedia,
        report_state: Callable[[SessionChange], Awaitable[None]],
        factory: BrowserSessionFactory | None = None,
        memory_probe: ContextMemoryProbe | None = None,
        sequences: SequenceAllocator | None = None,
        media_origins: tuple[str, ...] = (),
        memory_limit_bytes: int = 800_000_000,
        memory_check_s: float = 30.0,
        poll_interval_s: float = 0.5,
        timeout_s: float = 30.0,
        monotonic: Callable[[], float] = time.monotonic,
        clock_ms: Callable[[], int] = lambda: time.time_ns() // 1_000_000,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if type(memory_limit_bytes) is not int or memory_limit_bytes <= 0:
            raise ValueError("invalid_memory_limit")
        for value in (memory_check_s, poll_interval_s, timeout_s):
            if (
                type(value) not in (float, int)
                or not math.isfinite(value)
                or value <= 0
            ):
                raise ValueError("invalid_interval")
        self._origins = {_origin(url) for url in media_origins}
        if any(origin[0] != "https" for origin in self._origins):
            raise ValueError("invalid_media_origin")
        self._site, self._media, self._report = site, media, report_state
        self._factory = factory if factory is not None else PlaywrightSessionFactory()
        self._probe = memory_probe if memory_probe is not None else PsutilMemoryProbe()
        self._sequences = sequences
        self._limit, self._check = memory_limit_bytes, memory_check_s
        self._poll_interval, self._timeout = poll_interval_s, timeout_s
        self._monotonic, self._clock, self._sleep = monotonic, clock_ms, sleep
        self._owner: asyncio.Task[None] | None = None
        self._session: BrowserSession | None = None
        self._obs: LiveObservation | None = None
        self._watch: asyncio.Task[None] | None = None
        self._restart = False
        self._isolated = False
        self._seen: set[tuple[str, str]] = set()
        self._revisions: dict[str, _Revision] = {}
        self._recalled: set[str] = set()

    async def start(self, channel: SourceChannel, callbacks: SourceCallbacks) -> None:
        if self._owner is not None and not self._owner.done():
            raise SourceError("already_running")
        if (
            channel.source_type != SourceType.NICHE_WEB_BROWSER
            or not channel.auth_profile_path.strip()
            or not channel.target_endpoint.strip()
        ):
            raise SourceError("invalid_channel")
        _origin(channel.target_endpoint)
        try:
            directory = Path(channel.auth_profile_path).resolve()
        except (ValueError, OSError, RuntimeError):
            directory = None
        if directory is None:
            raise SourceError("invalid_profile")
        self._channel, self._callbacks = channel, callbacks
        ready: _Ready = asyncio.get_running_loop().create_future()
        owner = asyncio.create_task(self._run(directory, ready))
        self._owner = owner

        def finished(_: asyncio.Task[None]) -> None:
            if not ready.done():
                ready.set_result("source_stopped")

        owner.add_done_callback(finished)
        try:
            reason = await asyncio.shield(ready)
            if isinstance(reason, asyncio.CancelledError):
                raise reason
            if reason is not None:
                await asyncio.gather(owner, return_exceptions=True)
                raise SourceError(reason)
        except asyncio.CancelledError:
            await self._join(owner)
            raise

    @staticmethod
    async def _join(task: asyncio.Task[None]) -> None:
        if not task.done() and not task.cancelling():
            task.cancel()
        await _finish(asyncio.gather(task, return_exceptions=True))

    async def stop(self) -> None:
        if self._owner is not None:
            await self._join(self._owner)

    async def _state(self, status: SessionStatus, reason: str) -> None:
        change = SessionChange(self._channel.source_id, status, reason, self._clock())
        try:
            await self._report(change)
            return
        except Exception:
            pass
        raise _End("state_report_failed")

    async def _run(self, directory: Path, ready: _Ready) -> None:
        with _profile_lock:
            if directory in _profiles:
                ready.set_result("profile_in_use")
                return
            _profiles.add(directory)
        self._isolated = False
        reason = "source_stopped"
        try:
            reason = await self._listen(directory, ready)
        except asyncio.CancelledError as cancelled:
            if not ready.done():
                ready.set_result(cancelled)
            raise
        except _End as failure:
            reason = str(failure)
        except Exception:
            reason = "source_service_failed"
        finally:
            if self._isolated:
                reason = "browser_exit_unconfirmed"
            else:
                with _profile_lock:
                    _profiles.discard(directory)
            self._seen.clear()
            self._revisions.clear()
            self._recalled.clear()
            if reason != "source_stopped":
                try:
                    await _finish(self._state(SessionStatus.OFFLINE_ALERTED, reason))
                except _End:
                    reason = "state_report_failed"
            if not ready.done():
                ready.set_result(reason)

    async def _listen(self, directory: Path, ready: _Ready) -> str:
        retries = 0
        while True:
            try:
                self._session = self._factory.create(directory)
                async with asyncio.timeout(self._timeout):
                    await self._session.start()
                    page = await self._session.navigate(self._channel.target_endpoint)
                self._restart = False
                self._watch = asyncio.create_task(self._monitor(self._session))
                await self._edge(page)
                await self._state(SessionStatus.ONLINE, "live_ready")
                if not ready.done():
                    ready.set_result(None)
                retries = 0
                await self._observe(page)
                reason = "memory_restart"
            except _End:
                raise
            except Exception:
                reason = "browser_disconnected"
            finally:
                await _finish(self._retire())
            if self._isolated:
                return "browser_exit_unconfirmed"
            if reason == "memory_restart":
                continue
            if retries == len(_DELAYS):
                return "reconnect_exhausted"
            if retries == 0:
                await self._state(SessionStatus.RECONNECTING, reason)
            await self._sleep(_DELAYS[retries])
            retries += 1

    async def _remove_observer(self) -> None:
        obs, self._obs = self._obs, None
        if obs is not None:
            async with asyncio.timeout(self._timeout):
                await obs.close()

    async def _retire(self) -> None:
        if self._watch is not None:
            self._watch.cancel()
            await asyncio.gather(self._watch, return_exceptions=True)
            self._watch = None
        session, self._session = self._session, None
        try:
            await self._remove_observer()
        except Exception:
            pass  # Closing the owning context also disposes page observers.
        if session is not None:
            self._isolated = True
            try:
                async with asyncio.timeout(self._timeout):
                    self._isolated = not await session.close()
            except Exception:
                pass

    async def _monitor(self, session: BrowserSession) -> None:
        while True:
            try:
                async with asyncio.timeout(self._timeout):
                    root = await session.root_process()
                    rss = await self._probe.rss(root)
                if type(rss) is int and rss > self._limit:
                    self._restart = True
                    return
            except Exception:
                pass  # Never infer ownership or an overrun from a failed sample.
            await self._sleep(self._check)
            await asyncio.sleep(0)

    async def _authenticated(self, page: Page) -> None:
        async with asyncio.timeout(self._timeout):
            state = await self._site.login_state(page)
        if state == "expired":
            raise _End("login_expired")
        if state != "authenticated":
            raise _Disconnected("login_unconfirmed")

    async def _edge(self, page: Page, missing_since: float | None = None) -> None:
        # The site performs the snapshot/observer installation as one page operation.
        while True:
            await self._authenticated(page)
            async with asyncio.timeout(self._timeout):
                self._obs = await self._site.establish_live_edge(page)
            if self._obs is not None:
                self._seen.clear()
                self._revisions.clear()
                self._recalled.clear()
                return
            now = self._monotonic()
            if missing_since is None:
                missing_since = now
            remaining = 60.0 - (now - missing_since)
            if remaining <= 0:
                raise _End("container_missing")
            await self._sleep(min(remaining, self._poll_interval))
            await asyncio.sleep(0)

    async def _observe(self, page: Page) -> None:
        while not self._restart:
            await self._authenticated(page)
            assert self._obs is not None
            async with asyncio.timeout(self._timeout):
                batch = await self._obs.poll()
            missing_since = None if batch.container_present else self._monotonic()
            # A final drain may contain proven live events preceding container loss.
            for event in batch.events:
                await self._event(page, event)
            if missing_since is not None:
                await self._remove_observer()
                await self._edge(page, missing_since)
            elif not batch.events:
                await self._sleep(self._poll_interval)
            await asyncio.sleep(0)

    async def _event(self, page: Page, event: NewMessage | Edit | Recall) -> None:
        if isinstance(event, NewMessage):
            await self._new(page, event)
            return
        if not isinstance(event, (Edit, Recall)):
            raise _End("invalid_dom_event")
        mid = event.native_msg_id
        if not isinstance(mid, str) or not mid or not _timestamp(event.updated_at_ms):
            return
        if mid in self._recalled:
            return
        if isinstance(event, Recall):
            await self._deliver(
                lambda: self._callbacks.on_recall(
                    source_id=self._channel.source_id,
                    native_msg_id=mid,
                    updated_at_ms=event.updated_at_ms,
                )
            )
            self._recalled.add(mid)
            self._revisions.pop(mid, None)
            return
        old = self._revisions.get(mid)
        if old is not None and event.updated_at_ms < old.at:
            return
        if isinstance(event.content, TextEdit):
            if (
                old is None
                or old.at != event.content.base_revision_ms
                or old.kind
                not in (MessageType.TEXT, MessageType.MIXED, MessageType.LINK)
                or not isinstance(event.content.raw_text, str)
            ):
                return
            revision = _Revision(
                event.updated_at_ms,
                old.kind,
                old.sender_id,
                old.sender_name,
                old.assets,
            )
        elif isinstance(event.content, Snapshot) and _valid_snapshot(event.content):
            revision = await self._materialize(page, event.content, event.updated_at_ms)
        else:
            return
        edit = EditedMessage(
            source_id=self._channel.source_id,
            native_msg_id=mid,
            updated_at_ms=revision.at,
            sender_id=revision.sender_id,
            sender_name=revision.sender_name,
            msg_type=revision.kind,
            raw_text=event.content.raw_text,
            image_assets=revision.assets,
        )
        await self._deliver(lambda: self._callbacks.on_edit(edit))
        self._revisions[mid] = revision

    async def _new(self, page: Page, event: NewMessage) -> None:
        if not _timestamp(event.source_created_ms) or not _valid_snapshot(
            event.content
        ):
            raise _End("invalid_dom_event")
        if isinstance(event.native_msg_id, str) and event.native_msg_id:
            key = ("native", event.native_msg_id)
        elif event.native_msg_id is not None:
            raise _End("unproven_identity")
        elif _timestamp(event.sequence):
            key = ("sequence", str(event.sequence))
        elif (
            self._sequences is not None
            and isinstance(event.occurrence_key, str)
            and event.occurrence_key
        ):
            key = ("occurrence", event.occurrence_key)
        else:
            raise _End("unproven_identity")
        if key in self._seen:
            return
        source = self._channel.source_id
        kind, identity = key
        if kind == "occurrence":
            assert self._sequences is not None
            seq = await self._sequences.sequence_for(
                source_id=source, occurrence_key=identity
            )
            if not _timestamp(seq):
                raise _End("invalid_sequence")
            identity = str(seq)
        uid = json.dumps(
            (source, kind, identity), ensure_ascii=True, separators=(",", ":")
        )
        rev = await self._materialize(page, event.content, event.source_created_ms)
        message = IncomingMessage(
            source_id=source,
            msg_uid=uid,
            native_msg_id=event.native_msg_id,
            source_created_ms=rev.at,
            msg_type=rev.kind,
            raw_text=event.content.raw_text,
            sender_id=rev.sender_id,
            sender_name=rev.sender_name,
            image_assets=rev.assets,
        )
        await self._deliver(lambda: self._callbacks.on_message(message))
        self._seen.add(key)
        if event.native_msg_id is not None:
            self._revisions[event.native_msg_id] = rev

    async def _deliver(self, callback: Callable[[], Awaitable[None]]) -> None:
        attempt = 0
        while True:
            try:
                await _finish(callback())
                return
            except Exception:
                pass
            await self._sleep(_DELAYS[attempt])
            attempt = min(attempt + 1, len(_DELAYS) - 1)

    async def _materialize(self, page: Page, snap: Snapshot, stamp: int) -> _Revision:
        assets = []
        for image in snap.images:
            try:
                asset = await self._asset(page, image)
            except Exception:
                # Even an unavailable cookie jar or a broken provider owns one slot.
                digest = hashlib.sha256(
                    image.url.encode("utf-8", "surrogatepass")
                ).hexdigest()
                asset = ImageAsset(
                    orig_url="opaque:sha256:" + digest, local_path="", status="failed"
                )
            assets.append(asset)
        return _Revision(
            stamp, snap.msg_type, snap.sender_id, snap.sender_name, tuple(assets)
        )

    async def _asset(self, page: Page, image: DOMImage) -> ImageAsset:
        endpoint = _origin(self._channel.target_endpoint)
        if image.mode == "http":
            target = _origin(image.url)
            cookie = referer = ua = None
            if (
                endpoint[0] == target[0] == "https"
                and _origin(page.url) == endpoint
                and (target == endpoint or target in self._origins)
            ):
                cookies = await page.context.cookies([image.url])
                cookie = "; ".join(f"{c['name']}={c['value']}" for c in cookies) or None
                parts = urlsplit(page.url)
                referer = (
                    parts._replace(query="", fragment="").geturl()
                    if target == endpoint
                    else (f"{parts.scheme}://{parts.netloc}/")
                )
                ua = await page.evaluate("() => navigator.userAgent")
            return await self._media.fetch_http(
                _private_media_url(image.url),
                cookie=cookie,
                referer=referer,
                user_agent=ua,
            )

        async def acquire() -> bytes:
            if _origin(page.url) != endpoint:
                raise SourceError("untrusted_document")
            if image.mode == "screenshot" and image.element is not None:
                return await image.element.screenshot(type="png")
            if image.mode != "fetch":
                raise SourceError("invalid_image_mode")
            target = _origin(image.url.removeprefix("blob:"))
            if image.url.startswith("blob:") and target != endpoint:
                raise SourceError("untrusted_blob")
            trusted = endpoint[0] == target[0] == "https" and (
                target == endpoint or target in self._origins
            )
            page_origin = urlsplit(page.url)
            data = await page.evaluate(
                _FETCH,
                {
                    "url": image.url,
                    "pageOrigin": f"{page_origin.scheme}://{page_origin.netloc}",
                    "credentials": "include" if trusted else "omit",
                },
            )
            return base64.b64decode(data, validate=True)

        return await self._media.from_browser(
            orig_url=_private_media_url(image.url), data=acquire
        )
