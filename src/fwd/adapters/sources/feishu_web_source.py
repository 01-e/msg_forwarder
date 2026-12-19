"""Feishu chat capture. Site-specific evidence and durable recovery are injected."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import math
import re
import secrets
import sys
import threading
import time
import traceback
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import wraps
from importlib import import_module
from pathlib import Path
from typing import TYPE_CHECKING, Literal, ParamSpec, Protocol, TypeVar
from urllib.parse import urlsplit
from weakref import WeakSet

import structlog
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from fwd.domain.formatter import format_card, format_quote
from fwd.domain.masking import mask_secret, mask_text
from fwd.domain.models import (
    ImageAsset,
    MessageType,
    SessionStatus,
    SourceChannel,
    SourceType,
)
from fwd.ports.source_adapter import EditedMessage, IncomingMessage, SourceCallbacks

if TYPE_CHECKING:
    from playwright.async_api import BrowserContext, ElementHandle, Playwright

_psutil = import_module("psutil")
DEFAULT_FEISHU_MEMORY_LIMIT_BYTES = 1_610_612_736
_HOUR_MS = 3_600_000
_MEMORY_WARMUP_S = 90.0
_MEMORY_ROTATION_COOLDOWN_S = 300.0
_BROWSER_EXIT_GRACE_S = 5.0
_profiles: set[Path] = set()
_profile_lock = threading.Lock()
_P = ParamSpec("_P")
_T = TypeVar("_T")
_Ready = asyncio.Future[str | asyncio.CancelledError | None]


class SourceError(Exception):
    """Public errors contain only fixed local reason codes."""


class _Disconnected(Exception):
    def __init__(self, reason: str, diagnostic: dict[str, object]) -> None:
        super().__init__(reason)
        self.diagnostic = diagnostic


def _diagnose(exc: Exception) -> tuple[str, dict[str, object]]:
    if isinstance(exc, _Disconnected):
        return str(exc), exc.diagnostic
    message = str(exc)
    reason = "session_interrupted"
    if isinstance(exc, (PlaywrightTimeoutError, TimeoutError)):
        reason = "browser_timeout"
    elif isinstance(exc, PlaywrightError) and "ERR_TOO_MANY_REDIRECTS" in message:
        reason = "invalid_feishu_redirect"
    elif isinstance(exc, PlaywrightError) and any(marker in message.lower() for marker in (
        "processsingleton", "singletonlock", "profile appears to be in use",
        "user data directory is already in use",
    )):
        reason = "profile_in_use"
    elif isinstance(exc, SourceError) and message in {
        "invalid_feishu_redirect", "feishu_page_not_found", "feishu_navigation_failed",
        "feishu_web_home_url_required", "feishu_account_identity_unavailable",
        "feishu_tenant_mismatch", "feishu_account_identity_mismatch",
    }:
        reason = message
    # Driver call logs can contain whole documents, navigation URLs and launch arguments.
    # Keep the exception's headline and frame locations without source lines or locals.
    headline = message.splitlines()[0] if message else ""
    headline = re.sub(r"https?://\S+|<[^>]+>.*|(?:[A-Za-z]:[\\/]|/)[^\s]+", "[private]", headline)
    if reason == "session_interrupted" and re.fullmatch(r"[\w.+/-]+", headline):
        headline = mask_secret(headline)
    diagnostic: dict[str, object] = {
        "error": type(exc).__name__ + "(" + repr(mask_text(headline)[:400]) + ")",
        "frames": [f"{Path(frame.filename).name}:{frame.lineno}:{frame.name}"
                  for frame in traceback.extract_tb(exc.__traceback__)],
    }
    return reason, diagnostic


def _private_io(
    fn: Callable[_P, Awaitable[_T]],
) -> Callable[_P, Coroutine[object, object, _T]]:
    """Keep driver exceptions (including their implicit context) inside the boundary."""

    @wraps(fn)
    async def safe(*args: _P.args, **kwargs: _P.kwargs) -> _T:
        try:
            return await fn(*args, **kwargs)
        except Exception as exc:
            reason, diagnostic = _diagnose(exc)
        raise _Disconnected("browser_io_failed" if reason == "session_interrupted" else reason, diagnostic)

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
    offline_since_ms: int | None


@dataclass(frozen=True, slots=True, repr=False)
class RecoveryState(_Private):
    last_watermark_ms: int
    offline_since_ms: int | None
    skipped: tuple[tuple[int, int], ...] = ()


class RecoveryHooks(_PrivatePort, Protocol):
    """Per-source durable storage. Successful ingestion owns the watermark transaction."""

    async def read(self, source_id: str) -> RecoveryState: ...
    async def has_message(self, source_id: str, native_msg_id: str) -> bool: ...
    async def checkpoint_ingested(self, source_id: str, native_msg_id: str) -> None:
        """Advance only from the stored row. No-op for skipped or already checkpointed input."""
        ...

    async def session_changed(self, change: SessionChange) -> None: ...

    async def backfill_skipped(
        self, source_id: str, start_ms: int, end_ms: int
    ) -> None:
        """Atomically extend the exclusion and enqueue BACKFILL_SKIPPED once per outage."""
        ...

    async def parse_error(self, source_id: str, reason: str) -> None: ...


@dataclass(frozen=True, slots=True, repr=False, kw_only=True)
class DOMImage(_Private):
    url: str
    mode: Literal["http", "fetch", "screenshot", "browser"] = "http"
    # Stable content/version identity if the site rotates the access URL.
    asset_key: str = ""
    # The site must bind a screenshot to the image occurrence, not a recycled row.
    element: ElementHandle | None = None
    captured: ImageAsset | None = None


@dataclass(frozen=True, slots=True, repr=False, kw_only=True)
class MessageSnapshot(_Private):
    source_created_ms: int
    native_msg_id: str
    sender_id: str
    sender_name: str
    msg_type: MessageType | Literal["RICH", "QUOTE", "CARD", "FILE"]
    raw_text: str = ""
    images: tuple[DOMImage, ...] = ()
    quoted_text: str | None = None
    card_title: str | None = None
    card_summary: str | None = None
    card_link: str | None = None
    # Opaque parser reference for a partially rendered row with no native ID yet.
    reference: str = ""


@dataclass(frozen=True, slots=True, repr=False)
class Edit(_Private):
    native_msg_id: str
    updated_at_ms: int
    reference: str = ""
    snapshot: MessageSnapshot | None = None


@dataclass(frozen=True, slots=True, repr=False)
class Recall(_Private):
    """The parser emits this only for a positively identified native tombstone."""

    native_msg_id: str
    updated_at_ms: int


Event = MessageSnapshot | Edit | Recall
PageHealth = Literal[
    "ready", "container_missing", "qr_login", "expired", "disconnected"
]


class LiveObservation(_PrivatePort, Protocol):
    async def poll(self) -> tuple[Event, ...]:
        """Drain buffered events promptly. Remounts and recycled rows produce no events."""
        ...

    async def close(self) -> None: ...


class FeishuPageProtocol(_PrivatePort, Protocol):
    async def open_chat(self, page: Page, target_endpoint: str) -> Page | None:
        """Verify the chat and return the active page if it replaced the original."""
        ...

    async def probe(self, page: Page) -> PageHealth: ...

    async def observe(self, page: Page) -> LiveObservation:
        """Install a lossless observer and mark the initial visible baseline atomically.

        Keep buffering during history reads and transient container replacements.
        Report only certified new arrivals, edits and explicit recalls.
        """
        ...

    def history(
        self, page: Page, *, start_ms: int, end_ms: int
    ) -> AsyncIterator[MessageSnapshot]: ...

    async def read_snapshot(self, page: Page, reference: str) -> MessageSnapshot:
        """Resolve an ID/opaque row reference to its complete current message."""
        ...


class BrowserSession(_PrivatePort, Protocol):
    async def start(self) -> None: ...
    async def root_process(self) -> RootProcess: ...
    async def page(self) -> Page: ...
    async def new_page(self) -> Page: ...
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
        process = _psutil.Process(root.pid)
        return bool(process.create_time() != root.create_time or process.status() == "zombie")
    except _psutil.NoSuchProcess:
        return True


def _owned_processes(root: RootProcess) -> tuple[RootProcess, ...]:
    owned = [root]
    try:
        process = _psutil.Process(root.pid)
        if process.create_time() == root.create_time:
            for child in process.children(recursive=True):
                try:
                    owned.append(RootProcess(child.pid, child.create_time()))
                except _psutil.NoSuchProcess:
                    continue
    except _psutil.NoSuchProcess:
        pass
    return tuple(owned)


class PsutilMemoryProbe(_Private):
    @staticmethod
    def _measure(root: RootProcess) -> int:
        proc = _psutil.Process(root.pid)
        if proc.create_time() != root.create_time:
            raise SourceError("stale_browser_root")
        sizes: dict[tuple[int, float], tuple[int, int | None]] = {}
        for child in (proc, *proc.children(recursive=True)):
            identity = child.pid, child.create_time()
            if identity not in sizes:
                rss, pss = child.memory_info().rss, None
                if sys.platform == "linux":
                    try:
                        pss = getattr(child.memory_full_info(), "pss", None)
                    except _psutil.AccessDenied:
                        pass
                sizes[identity] = rss, pss
                if not child.is_running():
                    raise SourceError("unstable_browser_tree")
        if not proc.is_running():
            raise SourceError("stale_browser_root")
        # RSS includes whole shared mappings in every process. Use one consistent
        # measure for the tree, falling back to RSS if Linux PSS is unavailable.
        proportional = [pss for _, pss in sizes.values() if pss is not None]
        return sum(proportional) if len(proportional) == len(sizes) else sum(rss for rss, _ in sizes.values())

    @_private_io
    async def rss(self, root: RootProcess) -> int:
        return await asyncio.to_thread(self._measure, root)


def _retrieve_exception(future: asyncio.Future[_T]) -> None:
    if not future.cancelled():
        future.exception()


async def _start_driver() -> Playwright:
    from playwright.async_api import async_playwright

    manager = async_playwright()
    try:
        return await manager.start()
    finally:
        # Playwright may signal driver EOF both through an API call and through
        # its transport Future. Observe the latter for this driver only.
        owner = getattr(manager, "_client", None) or getattr(manager, "_connection", None)
        transport = getattr(owner, "_transport", None)
        failure = getattr(transport, "on_error_future", None)
        if isinstance(failure, asyncio.Future):
            failure.add_done_callback(_retrieve_exception)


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
        self._driver_start = asyncio.create_task(_start_driver())
        self._driver_start.add_done_callback(_retrieve_exception)
        self._driver = await asyncio.shield(self._driver_start)
        self._launch = asyncio.create_task(
            self._driver.chromium.launch_persistent_context(
                self.directory, headless=True, locale="zh-CN", args=[self._tag]
            )
        )
        self._launch.add_done_callback(_retrieve_exception)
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
    async def page(self) -> Page:
        assert self._context is not None
        pages = self._context.pages
        page = pages[0] if pages else await self._context.new_page()
        return page

    @_private_io
    async def new_page(self) -> Page:
        assert self._context is not None
        return await self._context.new_page()

    @_private_io
    async def close(self) -> bool:
        # A caller can cancel either handshake before start() receives its result.
        processes: tuple[RootProcess, ...] = ()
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
            if self._root is not None:
                processes = await asyncio.to_thread(_owned_processes, self._root)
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
        if processes:
            try:
                async with asyncio.timeout(_BROWSER_EXIT_GRACE_S):
                    while not await asyncio.to_thread(
                        lambda: all(_exited(process) for process in processes)
                    ):
                        await asyncio.sleep(0.1)
                    return True
            except TimeoutError:
                return False
        return self._launch is None or (
            self._context is None
            and await asyncio.to_thread(_find_root, self.directory, self._tag) is None
        )


class PlaywrightSessionFactory(_Private):
    def create(self, directory: Path) -> BrowserSession:
        return PlaywrightSession(directory)


class _BrowserGeneration(_Private):
    def __init__(self, session: BrowserSession) -> None:
        self.session = session
        self.started_at = asyncio.get_running_loop().time()
        self.retired: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        self.closed = asyncio.Event()
        self.leases = 0
        self.pages = 0
        self.sender_tabs: WeakSet[FeishuBrowserTab] = WeakSet()
        self.memory: asyncio.Task[None] | None = None

    def retire(self, reason: str) -> None:
        if not self.retired.done():
            self.retired.set_result(reason)

    async def wait_for_rotation(self) -> None:
        reason = await asyncio.shield(self.retired)
        if reason not in {"memory_restart", "profile_maintenance"}:
            raise _Fault(reason)

    async def page(self) -> Page:
        self.pages += 1
        return await (self.session.page() if self.pages == 1 else self.session.new_page())

    def monitor(self, watch: Callable[[], Awaitable[None]]) -> None:
        if self.memory is not None or self.retired.done():
            return

        async def rotate() -> None:
            await watch()
            self.retire("memory_restart")

        self.memory = asyncio.create_task(rotate())
        self.memory.add_done_callback(_retrieve_exception)


class _BrowserProfile(_Private):
    def __init__(self, directory: Path, factory: BrowserSessionFactory) -> None:
        self.directory, self.factory = directory, factory
        self.loop = asyncio.get_running_loop()
        self.members = 0
        self.lock = asyncio.Lock()
        # Serialize initial tab assignment and redirect discovery. Consumption
        # runs outside this lock and each observer owns its own page.
        self.navigation = asyncio.Lock()
        self.sending = asyncio.Lock()
        self.starting: set[_Ready] = set()
        self.observing = asyncio.Event()
        self.observing.set()
        self.operator = asyncio.Lock()
        self.available = asyncio.Event()
        self.available.set()
        self.generation: _BrowserGeneration | None = None
        self.start_failure: tuple[int, str] = (0, "")
        self.isolated = False
        self.next_rotation = 0.0

    def observer_installed(self, ready: _Ready) -> None:
        self.starting.discard(ready)
        if not self.starting:
            self.observing.set()

    async def acquire(self, timeout: float) -> _BrowserGeneration:
        revision = self.start_failure[0]
        while True:
            await self.available.wait()
            async with self.lock:
                if not self.available.is_set():
                    continue
                if self.isolated:
                    raise _Fault("browser_exit_unconfirmed")
                if self.start_failure[0] != revision:
                    raise _Fault(self.start_failure[1])
                current = self.generation
                if current is None:
                    current = _BrowserGeneration(self.factory.create(self.directory))
                    self.generation = current
                    try:
                        async with asyncio.timeout(timeout):
                            await current.session.start()
                    except asyncio.CancelledError:
                        await _finish(self._shutdown(current, timeout))
                        raise
                    except Exception as exc:
                        self.start_failure = revision + 1, _diagnose(exc)[0]
                        await _finish(self._shutdown(current, timeout))
                        raise
                if not current.retired.done():
                    current.leases += 1
                    return current
            await current.closed.wait()

    async def _shutdown(self, current: _BrowserGeneration, timeout: float) -> None:
        confirmed = False
        try:
            if current.memory is not None:
                current.memory.cancel()
                await asyncio.gather(current.memory, return_exceptions=True)
            shutdown = asyncio.create_task(current.session.close())
            shutdown.add_done_callback(_retrieve_exception)
            async with asyncio.timeout(timeout):
                confirmed = await asyncio.shield(shutdown)
        except Exception:
            pass  # Quarantine the profile if browser exit cannot be verified.
        finally:
            self.isolated = not confirmed
            # All leases have drained. Idle senders must not retain a closed
            # page or use the retired root for their periodic memory sample.
            for tab in current.sender_tabs:
                if tab.generation is current:
                    tab.page = None
                    tab.generation = None
            self.generation = None
            current.closed.set()

    async def release(self, current: _BrowserGeneration, timeout: float) -> None:
        async with self.lock:
            current.leases -= 1
            if current.leases == 0 and current.retired.done():
                await self._shutdown(current, timeout)


class FeishuBrowserPool(_Private):
    """Reference-count persistent contexts by normalized profile directory."""

    def __init__(self, sessions: BrowserSessionFactory | None = None) -> None:
        self._factory = sessions if sessions is not None else PlaywrightSessionFactory()
        self._entries: dict[Path, _BrowserProfile] = {}

    def attach(self, directory: Path) -> _BrowserProfile:
        directory = directory.resolve()
        with _profile_lock:
            profile = self._entries.get(directory)
            if (profile is not None and
                    (profile.isolated or profile.loop is not asyncio.get_running_loop())):
                raise SourceError("profile_in_use")
            if profile is None:
                if directory in _profiles:
                    raise SourceError("profile_in_use")
                profile = self._entries[directory] = _BrowserProfile(directory, self._factory)
                _profiles.add(directory)
            profile.members += 1
            return profile

    async def detach(self, profile: _BrowserProfile, timeout: float) -> None:
        async with profile.lock:
            profile.members -= 1
            if not profile.members and profile.generation is not None:
                await profile._shutdown(profile.generation, timeout)
            with _profile_lock:
                if not profile.members and not profile.isolated:
                    self._entries.pop(profile.directory)
                    _profiles.discard(profile.directory)


_default_pool = FeishuBrowserPool()


async def wait_for_profile(directory: Path) -> None:
    # The daemon schedules recovery and source startup in the same turn.
    await asyncio.sleep(0)
    profile = _default_pool._entries.get(directory.resolve())
    if profile is not None:
        await profile.observing.wait()
        await profile.available.wait()


@asynccontextmanager
async def profile_operation(
    directory: Path, *, exclusive: bool, timeout: float = 30,
) -> AsyncIterator[Page | None]:
    """Coordinate a console operation with the collector and sender profile leases."""
    profile = _default_pool.attach(directory)
    try:
        async with profile.operator:
            if exclusive:
                try:
                    async with profile.lock:
                        profile.available.clear()
                        current = profile.generation
                        if current is not None:
                            current.retire("profile_maintenance")
                            if not current.leases:
                                await _finish(profile._shutdown(current, timeout))
                    if current is not None:
                        async with asyncio.timeout(timeout):
                            await current.closed.wait()
                    if profile.isolated:
                        raise SourceError("browser_exit_unconfirmed")
                    yield None
                finally:
                    profile.available.set()
            else:
                while True:
                    current = await profile.acquire(timeout)
                    page = None
                    popups: list[Page] = []

                    def remember_popup(popup: Page) -> None:
                        popups.append(popup)

                    async def open_page() -> None:
                        nonlocal page
                        page = await current.page()
                        page.on("popup", remember_popup)

                    async def close_pages() -> None:
                        tabs = (*popups, page) if page is not None else tuple(popups)
                        async with asyncio.timeout(timeout):
                            await asyncio.gather(*(tab.close() for tab in tabs if not tab.is_closed()))

                    try:
                        async with profile.navigation:
                            if not current.retired.done():
                                await _finish(open_page())
                        if page is not None:
                            yield page
                            return
                    finally:
                        try:
                            await _finish(close_pages())
                        finally:
                            await _finish(profile.release(current, timeout))
    finally:
        await _finish(_default_pool.detach(profile, timeout))


class FeishuBrowserTab:
    """A persistent pool member with a page leased only during send operations."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.profile: _BrowserProfile | None = None
        self.current: _BrowserGeneration | None = None
        self.generation: _BrowserGeneration | None = None
        self.page: Page | None = None

    async def start(self, timeout: float) -> Page:
        if self.profile is None:
            self.profile = _default_pool.attach(self.directory)
        profile = self.profile
        if self.current is not None:
            assert self.page is not None
            return self.page
        await profile.observing.wait()
        await profile.sending.acquire()
        try:
            current = await profile.acquire(timeout)
            # A recovering source may navigate the shared app and invalidate an
            # in-flight editor. Serialize opening pages with the entire send,
            # while leaving live observation on established tabs independent.
            try:
                await profile.navigation.acquire()
            except BaseException:
                await _finish(profile.release(current, timeout))
                raise
        except BaseException:
            profile.sending.release()
            raise
        self.current = current
        try:
            if self.generation is not current or self.page is None or self.page.is_closed():
                if current.retired.done():
                    raise SourceError("browser generation retired")
                self.page = await current.page()
                self.generation = current
                current.sender_tabs.add(self)
            return self.page
        except Exception:
            current.retire("session_interrupted")
            await _finish(self.release(timeout))
            raise
        except BaseException:
            await _finish(self.release(timeout))
            raise

    async def release(self, timeout: float) -> None:
        profile, current = self.profile, self.current
        if profile is None or current is None:
            return
        self.current = None
        profile.navigation.release()
        try:
            await _finish(profile.release(current, timeout))
        finally:
            profile.sending.release()

    async def root_identity(self) -> tuple[int, float]:
        profile = self.profile
        if profile is None:
            raise SourceError("browser_root_unavailable")
        async with profile.lock:
            generation = profile.generation
            if generation is None or generation.retired.done() or profile.isolated:
                raise SourceError("browser_root_unavailable")
            if self.generation is not generation:
                self.page = None
                self.generation = generation
                generation.sender_tabs.add(self)
            root = await generation.session.root_process()
        return root.pid, root.create_time

    async def rotate(self, timeout: float) -> None:
        profile, generation = self.profile, self.generation
        if profile is None or generation is None:
            return
        async with profile.lock:
            now = profile.loop.time()
            allowed_at = max(profile.next_rotation, generation.started_at + _MEMORY_WARMUP_S)
            if profile.generation is generation and not generation.retired.done() and now >= allowed_at:
                profile.next_rotation = now + _MEMORY_ROTATION_COOLDOWN_S
                generation.retire("memory_restart")
                if not generation.leases:
                    await profile._shutdown(generation, timeout)

    async def close(self, timeout: float) -> bool:
        profile = self.profile
        if profile is None:
            return True
        try:
            if self.page is not None and not self.page.is_closed():
                await self.page.close()
        finally:
            await self.release(timeout)
            await _default_pool.detach(profile, timeout)
            self.profile = None
            self.page = None
            self.generation = None
        return not profile.isolated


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


async def _page_local_asset(
    media: BrowserMedia, page: Page, image: DOMImage, expected: tuple[str, str, int]
) -> ImageAsset:
    @_private_io
    async def acquire() -> bytes:
        if _origin(page.url) != expected:
            raise SourceError("untrusted_document")
        if image.url.startswith("blob:"):
            if _origin(image.url.removeprefix("blob:")) != expected:
                raise SourceError("untrusted_blob")
        elif not image.url.startswith("data:image/png;base64,"):
            raise SourceError("invalid_browser_image")
        parts = urlsplit(page.url)
        result = await page.evaluate(
            _FETCH,
            {
                "url": image.url,
                "pageOrigin": f"{parts.scheme}://{parts.netloc}",
                "credentials": "omit",
            },
        )
        return base64.b64decode(result, validate=True)

    return await media.from_browser(orig_url=_private_media_url(image.url), data=acquire)


async def _finish(operation: Awaitable[_T]) -> _T:
    task = asyncio.ensure_future(operation)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.gather(task, return_exceptions=True)
        raise


class _Fault(Exception):
    """Fixed internal codes; never construct from an injected exception."""


class _Parse(_Fault):
    pass


class FeishuWebSource(_Private):
    def __init__(
        self,
        *,
        parser: FeishuPageProtocol,
        media: BrowserMedia,
        recovery: RecoveryHooks,
        sessions: BrowserSessionFactory | None = None,
        pool: FeishuBrowserPool | None = None,
        own_account_ids: frozenset[str] = frozenset(),
        memory: ContextMemoryProbe | None = None,
        media_origins: tuple[str, ...] = (),
        memory_limit_bytes: int = DEFAULT_FEISHU_MEMORY_LIMIT_BYTES,
        memory_check_s: float = 30.0,
        poll_interval_s: float = 0.5,
        timeout_s: float = 30.0,
        clock_ms: Callable[[], int] = lambda: time.time_ns() // 1_000_000,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if type(memory_limit_bytes) is not int or memory_limit_bytes <= 0:
            raise ValueError("invalid_memory_limit")
        for interval in (memory_check_s, poll_interval_s, timeout_s):
            if (
                type(interval) not in (int, float)
                or interval <= 0
                or not math.isfinite(interval)
            ):
                raise ValueError("invalid_interval")
        self._origins = {_origin(url) for url in media_origins}
        if any(origin[0] != "https" for origin in self._origins):
            raise ValueError("invalid_media_origin")
        self._parser, self._media, self._hooks = parser, media, recovery
        self._own_account_ids = own_account_ids
        if pool is not None and sessions is not None:
            raise ValueError("configure either a profile pool or a session factory")
        self._pool = pool if pool is not None else (
            FeishuBrowserPool(sessions) if sessions is not None else _default_pool
        )
        self._memory = memory if memory is not None else PsutilMemoryProbe()
        self._memory_limit = memory_limit_bytes
        self._check, self._poll, self._timeout = (
            memory_check_s,
            poll_interval_s,
            timeout_s,
        )
        self._clock, self._now, self._sleep = clock_ms, monotonic, sleep
        self._lock = asyncio.Lock()
        self._owner: asyncio.Task[None] | None = None
        self._page: Page | None = None
        self._offline: int | None = None
        self._rotation_at: int | None = None
        self._skipped: tuple[tuple[int, int], ...] = ()
        self._last_window: tuple[int, int] | None = None
        self._known: dict[str, int] = {}
        self._pending: dict[str, list[Edit | Recall]] = {}
        self._recalled: set[str] = set()
        self._images: dict[str, tuple[tuple[bytes, ...], tuple[ImageAsset, ...]]] = {}
        self._document_origin: tuple[str, str, int]
        self._state_sync_failed = False

    async def start(self, channel: SourceChannel, callbacks: SourceCallbacks) -> None:
        if self._owner is not None and not self._owner.done():
            raise SourceError("already_running")
        if (
            channel.source_type != SourceType.FEISHU_CHAT
            or not channel.auth_profile_path.strip()
            or not channel.target_endpoint.strip()
            or type(channel.heartbeat_interval_sec) is not int
            or channel.heartbeat_interval_sec <= 0
        ):
            raise SourceError("invalid_channel")
        try:
            directory = Path(channel.auth_profile_path).resolve()
        except Exception:
            directory = None
        if directory is None:
            raise SourceError("invalid_profile")
        self._channel, self._callbacks = channel, callbacks
        self._known.clear()
        self._pending.clear()
        self._recalled.clear()
        self._images.clear()
        self._last_window = None
        ready: _Ready = asyncio.get_running_loop().create_future()
        owner = asyncio.create_task(self._run(directory, ready))
        self._owner = owner

        def finished(_: asyncio.Task[None]) -> None:
            if not ready.done():
                ready.set_result("source_stopped")

        owner.add_done_callback(finished)
        try:
            result = await asyncio.shield(ready)
        except asyncio.CancelledError:
            await self.stop()
            raise
        if isinstance(result, asyncio.CancelledError):
            raise result
        if result is not None:
            raise SourceError(result)

    async def stop(self) -> None:
        task = self._owner
        if task is not None:
            if not task.done() and not task.cancelling():
                task.cancel()
            await _finish(asyncio.gather(task, return_exceptions=True))

    async def _state(
        self, status: SessionStatus, reason: str, at: int | None = None
    ) -> None:
        await _finish(
            self._hooks.session_changed(
                SessionChange(
                    self._channel.source_id,
                    status,
                    reason,
                    self._clock() if at is None else at,
                    None if status == SessionStatus.ONLINE else self._offline,
                )
            )
        )

    async def _run(self, directory: Path, ready: _Ready) -> None:
        try:
            profile = self._pool.attach(directory)
        except SourceError as exc:
            ready.set_result(str(exc))
            return
        reason: str | asyncio.CancelledError = "source_stopped"
        profile.starting.add(ready)
        profile.observing.clear()
        try:
            state = await self._hooks.read(self._channel.source_id)
            self._offline = state.offline_since_ms
            await self._listen(profile, ready)
        except asyncio.CancelledError as exc:
            reason = exc
            raise
        except _Fault as fault:
            reason = str(fault)
        except Exception as exc:
            reason = "source_service_failed"
            structlog.get_logger().error("Feishu source failed", reason=reason, **_diagnose(exc)[1])
        finally:
            profile.observer_installed(ready)
            await _finish(self._pool.detach(profile, self._timeout))
            if not ready.done():
                ready.set_result(reason)

    async def _listen(self, profile: _BrowserProfile, ready: _Ready) -> None:
        retries = 0
        self._rotation_at = None
        while True:
            self._online = False
            self._gap_at: int | None = None
            try:
                await self._attempt(profile, ready)
                reason = "memory_restart"
            except _Fault as fault:
                reason = str(fault)
                if reason == "login_required" and retries == 0:
                    structlog.get_logger().warning(
                        "飞书会话需要登录。请执行 fwd auth login --source <source_id>",
                        source_id=self._channel.source_id, reason=reason,
                    )
            except Exception as exc:
                reason, diagnostic = _diagnose(exc)
                structlog.get_logger().error(
                    "Feishu listener interrupted", source_id=self._channel.source_id,
                    reason=reason, **diagnostic,
                )
            if self._online:
                retries = 0
            if reason == "memory_restart" and not profile.isolated:
                self._rotation_at = self._gap_at
                continue
            if self._offline is None:
                interrupted_at = self._rotation_at if self._rotation_at is not None else self._gap_at
                self._offline = self._clock() if interrupted_at is None else interrupted_at
            self._rotation_at = None
            if profile.isolated or retries == 3:
                code = "browser_exit_unconfirmed" if profile.isolated else reason
                await self._state(SessionStatus.OFFLINE_ALERTED, code)
                raise _Fault(code)
            # Each attempt drains and closes its observer before reporting an outage.
            # A failed ONLINE write during healthy consumption is retried in place.
            if retries == 0 and self._page is None:
                await self._state(SessionStatus.RECONNECTING, reason)
            retries += 1
            await self._sleep(10.0)

    async def _healthy(self, page: Page) -> None:
        since = self._now()
        first_ms = self._clock()
        while True:
            async with asyncio.timeout(self._timeout):
                state = await self._parser.probe(page)
            if state == "ready":
                return
            if state != "container_missing":
                self._gap_at = first_ms
                raise _Fault(
                    "login_required"
                    if state in ("qr_login", "expired")
                    else "disconnected"
                )
            remaining = 60 - (self._now() - since)
            if remaining <= 0:
                self._gap_at = first_ms
                raise _Fault("container_missing")
            await self._sleep(min(remaining, self._poll))

    async def _heartbeat(self, page: Page) -> None:
        while True:
            await self._sleep(self._channel.heartbeat_interval_sec)
            await self._healthy(page)

    async def _watch_memory(self, profile: _BrowserProfile, session: BrowserSession) -> None:
        allowed_at = max(profile.next_rotation, self._now() + _MEMORY_WARMUP_S)
        source_id = self._channel.source_id
        warned = False
        while True:
            try:
                async with asyncio.timeout(self._timeout):
                    size = await self._memory.rss(await session.root_process())
            except Exception:
                pass  # An unverifiable process tree cannot authorize a restart.
            else:
                if type(size) is int and size > self._memory_limit:
                    now = self._now()
                    if now >= allowed_at:
                        profile.next_rotation = now + _MEMORY_ROTATION_COOLDOWN_S
                        structlog.get_logger().info(
                            "Rotating Feishu browser for memory pressure",
                            source_id=source_id,
                            memory_bytes=size, limit_bytes=self._memory_limit,
                        )
                        return
                    if not warned:
                        structlog.get_logger().warning(
                            "Feishu browser RAM above limit during restart cooldown",
                            source_id=source_id,
                            memory_bytes=size, limit_bytes=self._memory_limit,
                        )
                        warned = True
                else:
                    warned = False
            await self._sleep(self._check)

    async def _close(
        self, profile: _BrowserProfile, current: _BrowserGeneration,
        page: Page | None, observer: LiveObservation | None,
    ) -> None:
        async with self._lock:
            self._page = None
            try:
                if observer is not None:
                    async with asyncio.timeout(self._timeout):
                        await observer.close()
            except Exception:
                pass  # Page teardown also disposes the observer.
            finally:
                try:
                    if not current.retired.done() and page is not None:
                        async with asyncio.timeout(self._timeout):
                            await page.close()
                except Exception:
                    pass  # The generation may have closed the page already.
                finally:
                    await profile.release(current, self._timeout)

    async def _attempt(self, profile: _BrowserProfile, ready: _Ready) -> None:
        current = await profile.acquire(self._timeout)
        page = None
        observer = None
        rotation = asyncio.create_task(current.wait_for_rotation())
        watches = [rotation]
        resume = getattr(self._parser, "resume_chat", None)
        try:
            while True:
                async with self._lock:
                    async with profile.navigation:
                        if current.retired.done():
                            await rotation
                            return
                        async with asyncio.timeout(self._timeout):
                            if page is None:
                                page = await current.page()
                                active = await self._parser.open_chat(page, self._channel.target_endpoint)
                                if isinstance(active, Page) and active is not page:
                                    original, page = page, active
                                    if not original.is_closed():
                                        await original.close()
                            else:
                                assert resume is not None
                                await resume(page)
                        await self._healthy(page)
                        async with asyncio.timeout(self._timeout):
                            observer = await self._parser.observe(page)
                        self._document_origin = _origin(page.url)
                        self._page = page
                        watches.append(asyncio.create_task(self._heartbeat(page)))
                        recovered = self._clock()
                        observer, history, watermark = await self._restore(page, observer, recovered)
                        await asyncio.sleep(0)
                        for watch in reversed(watches):
                            if watch.done():
                                watch.result()
                        if rotation.done():
                            return
                        async with asyncio.timeout(self._timeout):
                            initial = await observer.poll()
                    # Keep history and live events ordered under the source lock.
                    # A callback can synchronously recall through this same profile.
                    profile.observer_installed(ready)
                    for event in history:
                        await self._handoff(page, event)
                    if watermark is not None:
                        self._last_window = (watermark, recovered)
                    await self._deliver(page, initial, ready_at=recovered)
                    self._rotation_at = None
                    current.monitor(lambda: self._watch_memory(profile, current.session))
                    if not ready.done():
                        ready.set_result(None)
                try:
                    await self._stream(page, observer, watches)
                    return
                except PlaywrightError as exc:
                    if (resume is None or current.retired.done()
                            or "execution context was destroyed" not in str(exc).lower() or page.is_closed()):
                        raise
                    self._offline = self._clock()
                    self._online = False
                    self._page = None
                    heartbeat = watches.pop()
                    heartbeat.cancel()
                    await asyncio.gather(heartbeat, return_exceptions=True)
                    await self._state(SessionStatus.RECONNECTING, "session_interrupted")
                    structlog.get_logger().warning(
                        "Feishu source document reloaded; restoring observer in place",
                        source_id=self._channel.source_id,
                    )
                    try:
                        async with asyncio.timeout(self._timeout):
                            await observer.close()
                    except (PlaywrightError, TimeoutError):
                        pass  # The prior JSHandle belongs to the destroyed document.
                    observer = None
        except Exception as exc:
            reason = str(exc) if isinstance(exc, _Fault) else _diagnose(exc)[0]
            # A navigation destroys this document's JSHandle, not the browser.
            # Close only this tab and let _listen recover from the saved watermark.
            page_reload = (
                self._page is not None and isinstance(exc, PlaywrightError)
                and "Execution context was destroyed" in str(exc)
            )
            if not page_reload and (current.leases == 1 or self._page is not None or reason == "login_required"):
                current.retire(reason)
            raise
        finally:
            if self._gap_at is None:
                self._gap_at = self._clock()
            self._page = None
            for watch in watches:
                watch.cancel()
            try:
                await asyncio.gather(*watches, return_exceptions=True)
            finally:
                await _finish(self._close(profile, current, page, observer))

    async def _restore(
        self, page: Page, observer: LiveObservation, recovered: int,
    ) -> tuple[LiveObservation, tuple[Event, ...], int | None]:
        state = await self._hooks.read(self._channel.source_id)
        self._skipped = state.skipped
        if state.offline_since_ms is not None:
            self._offline = state.offline_since_ms
        if self._offline is None and self._rotation_at is None:
            return observer, (), None
        watermark = state.last_watermark_ms
        if self._offline is None and self._rotation_at is not None:
            watermark = watermark or self._rotation_at
        try:
            rows = await self._recovery_rows(page, watermark, recovered, self._offline)
            return observer, rows, watermark
        except SourceError as exc:
            if str(exc) != "feishu_history_coverage_unverified":
                raise
            structlog.get_logger().warning(
                "Feishu history coverage unverified; rebuilding live baseline",
                source_id=self._channel.source_id,
                reason="feishu_history_coverage_unverified",
            )
            previous = observer
            async with asyncio.timeout(self._timeout):
                observer = await self._parser.observe(page)
                try:
                    buffered = await previous.poll()
                finally:
                    await previous.close()
            return observer, buffered, None

    async def _stream(
        self, page: Page, observer: LiveObservation, watches: list[asyncio.Task[None]]
    ) -> None:
        while not any(watch.done() for watch in watches):
            async with self._lock:
                async with asyncio.timeout(self._timeout):
                    batch = await observer.poll()
                events = await self._deliver(page, batch)
            if events:
                await asyncio.sleep(0)
            else:
                delay = asyncio.ensure_future(self._sleep(self._poll))
                try:
                    await asyncio.wait(
                        [delay, *watches], return_when=asyncio.FIRST_COMPLETED
                    )
                    if delay.done():
                        delay.result()
                finally:
                    delay.cancel()
                    await asyncio.gather(delay, return_exceptions=True)
        for watch in watches:
            if watch.done():
                watch.result()

    async def _deliver(
        self, page: Page, events: tuple[Event, ...], *, ready_at: int | None = None
    ) -> bool:
        aligned = False
        for event in events:
            accepted = await self._handoff(page, event)
            if accepted and not aligned:
                await self._align_online(self._clock(), check_store=True)
                aligned = True
        if not events and not self._online:
            await self._align_online(self._clock() if ready_at is None else ready_at)
        return bool(events)

    async def _align_online(self, at: int, *, check_store: bool = False) -> None:
        try:
            if self._online:
                if not check_store:
                    return
                # The store retains an outage timestamp until the live observer recovers.
                saved = await self._hooks.read(self._channel.source_id)
                if saved.offline_since_ms is None:
                    self._state_sync_failed = False
                    return
                self._online = False
            await self._state(SessionStatus.ONLINE, "live_ready", at)
        except Exception as exc:
            if not self._state_sync_failed:
                structlog.get_logger().error(
                    "Could not synchronize live Feishu source state",
                    source_id=self._channel.source_id, **_diagnose(exc)[1],
                )
            self._state_sync_failed = True
            return
        self._state_sync_failed = False
        self._offline = None
        self._online = True

    async def backfill(self, *, last_watermark_ms: int, recovered_at_ms: int) -> None:
        if not _timestamp(last_watermark_ms) or not _timestamp(recovered_at_ms):
            raise SourceError("invalid_recovery_window")
        reason = "backfill_failed"
        try:
            async with self._lock:
                if self._page is None or not self._online:
                    raise _Fault("source_not_ready")
                if self._last_window == (last_watermark_ms, recovered_at_ms):
                    return
                state = await self._hooks.read(self._channel.source_id)
                self._skipped = state.skipped
                rows = await self._recovery_rows(
                    self._page,
                    last_watermark_ms,
                    recovered_at_ms,
                    state.offline_since_ms,
                )
                for row in rows:
                    await self._handoff(self._page, row)
                self._last_window = (last_watermark_ms, recovered_at_ms)
                return
        except _Fault as fault:
            reason = str(fault)
        except Exception:
            pass
        raise SourceError(reason)

    async def _history_window(self, page: Page, start: int, end: int) -> list[MessageSnapshot]:
        # A stalled history viewport should not tear down a working live observer
        # and the sender sharing its browser. Never retry ingestion callbacks here.
        for attempt in range(2):
            try:
                history = self._parser.history(page, start_ms=start, end_ms=end)
                async with asyncio.timeout(self._timeout):
                    return [row async for row in history if start <= row.source_created_ms <= end]
            except TimeoutError:
                async with asyncio.timeout(self._timeout):
                    if await self._parser.probe(page) != "ready":
                        raise
                structlog.get_logger().warning(
                    "Feishu history read timed out", source_id=self._channel.source_id, attempt=attempt + 1,
                )
        raise SourceError("feishu_history_coverage_unverified")

    async def _recovery_rows(
        self, page: Page, watermark: int, recovered: int, since: int | None
    ) -> tuple[MessageSnapshot, ...]:
        if since is not None and recovered < since:
            raise _Fault("invalid_recovery_window")
        if since is not None and recovered - since > _HOUR_MS:
            await _finish(
                self._hooks.backfill_skipped(self._channel.source_id, since, recovered)
            )
            self._skipped = (*self._skipped, (since, recovered))
        else:
            start = watermark or since
            if start is not None:
                if start > recovered:
                    raise _Fault("invalid_recovery_window")
                rows = await self._history_window(page, start, recovered)
                return tuple(sorted(rows, key=lambda item: item.source_created_ms))
        return ()

    async def _handoff(self, page: Page, event: Event) -> bool:
        if asyncio.current_task() is not self._owner:
            # Explicit callers own retries. The public boundary sanitizes their error.
            return await self._event(page, event)
        while True:
            try:
                return await self._event(page, event)
            except Exception:
                # Keep the drained event, its order, and the original recovery instant.
                # A transient local transaction failure is not a new browser outage.
                await self._sleep(self._poll)

    async def _event(self, page: Page, event: Event) -> bool:
        try:
            if isinstance(event, MessageSnapshot):
                return await self._new(page, event)
            elif isinstance(event, (Edit, Recall)):
                mid = event.native_msg_id
                if not mid.strip() and isinstance(event, Edit) and event.reference:
                    resolved = await self._snapshot(page, event.reference, "")
                    mid = resolved.native_msg_id
                    event = Edit(mid, event.updated_at_ms)
                if not mid.strip() or not _timestamp(event.updated_at_ms):
                    raise _Parse("invalid_change")
                if mid in self._recalled:
                    return False
                if mid in self._known or await self._hooks.has_message(
                    self._channel.source_id, mid
                ):
                    await self._mutation(page, event)
                    return True
                else:
                    # A live change may arrive before the add in another queued batch.
                    self._pending.setdefault(mid, []).append(event)
            else:
                raise _Parse("invalid_event")
        except _Parse as fault:
            await _finish(self._hooks.parse_error(self._channel.source_id, str(fault)))
        return False

    async def _snapshot(
        self, page: Page, ref: str, expected_id: str
    ) -> MessageSnapshot:
        if not ref.strip():
            raise _Parse("missing_message_reference")
        try:
            async with asyncio.timeout(self._timeout):
                row = await self._parser.read_snapshot(page, ref)
        except Exception:
            row = None
        if row is None or (expected_id and row.native_msg_id != expected_id):
            raise _Parse("snapshot_unavailable")
        return row

    @staticmethod
    def _identity(row: MessageSnapshot) -> bool:
        return all(
            isinstance(v, str) and v.strip()
            for v in (row.native_msg_id, row.sender_id, row.sender_name)
        )

    async def _new(self, page: Page, row: MessageSnapshot) -> bool:
        if not _timestamp(row.source_created_ms):
            raise _Parse("invalid_message_time")
        if any(lo <= row.source_created_ms <= hi for lo, hi in self._skipped):
            self._pending.pop(row.native_msg_id, None)
            return False
        if not self._identity(row):
            original_time = row.source_created_ms
            row = await self._snapshot(
                page, row.native_msg_id or row.reference, row.native_msg_id
            )
            if not self._identity(row):
                raise _Parse("missing_message_identity")
            if (
                not _timestamp(row.source_created_ms)
                or row.source_created_ms != original_time
            ):
                raise _Parse("invalid_message_time")
        mid = row.native_msg_id
        source = self._channel.source_id
        if (row.sender_id not in self._own_account_ids
                and mid not in self._known and not await self._hooks.has_message(source, mid)):
            msg = IncomingMessage(
                source_id=source,
                native_msg_id=mid,
                msg_uid=f"{source}:{mid}",
                source_created_ms=row.source_created_ms,
                msg_type=self._kind(row),
                sender_id=row.sender_id,
                sender_name=row.sender_name,
                raw_text=row.raw_text,
                image_assets=await self._assets(page, row),
                quoted_text=row.quoted_text,
                card_title=row.card_title,
                card_summary=row.card_summary,
                card_link=row.card_link,
            )
            await _finish(self._callbacks.on_message(msg))
        if mid not in self._known:
            await _finish(self._hooks.checkpoint_ingested(source, mid))
            self._known[mid] = -1
        changes = self._pending.get(mid, [])
        while changes:
            await self._event(page, changes[0])
            changes.pop(0)
        self._pending.pop(mid, None)
        return True

    @staticmethod
    def _kind(row: MessageSnapshot) -> MessageType | Literal["QUOTE", "CARD", "FILE"]:
        if row.msg_type == "RICH":
            if row.images:
                return MessageType.MIXED if row.raw_text else MessageType.IMAGE
            return MessageType.TEXT
        if isinstance(row.msg_type, MessageType) or row.msg_type in (
            "QUOTE",
            "CARD",
            "FILE",
        ):
            return row.msg_type
        raise _Parse("invalid_message_kind")

    async def _mutation(self, page: Page, change: Edit | Recall) -> None:
        mid, at = change.native_msg_id, change.updated_at_ms
        if mid in self._recalled:
            return
        source = self._channel.source_id
        if isinstance(change, Recall):
            await _finish(
                self._callbacks.on_recall(
                    source_id=source,
                    native_msg_id=mid,
                    updated_at_ms=at,
                )
            )
            self._recalled.add(mid)
            self._images.pop(mid, None)
            return
        if at <= self._known.get(mid, -1):
            return
        row = change.snapshot or await self._snapshot(page, change.reference or mid, mid)
        if row.native_msg_id != mid or not self._identity(row):
            raise _Parse("missing_message_identity")
        if row.sender_id in self._own_account_ids:
            return
        kind = self._kind(row)
        text = row.raw_text
        if kind == "CARD":
            formatted = format_card(row.card_title, row.card_summary, row.card_link)
            if formatted is None:
                raise _Parse("empty_edited_card")
            kind, text = MessageType.CARD_DOWNGRADED, formatted
        elif kind == "QUOTE":
            kind, text = (
                MessageType.QUOTE_DOWNGRADED,
                format_quote(row.quoted_text, text),
            )
        elif kind == "FILE":
            raise _Parse("unsupported_file_edit")
        edit = EditedMessage(
            source_id=source,
            native_msg_id=mid,
            updated_at_ms=at,
            msg_type=kind,
            sender_id=row.sender_id,
            sender_name=row.sender_name,
            raw_text=text,
            image_assets=await self._assets(page, row),
        )
        await _finish(self._callbacks.on_edit(edit))
        self._known[mid] = at

    async def _assets(self, page: Page, row: MessageSnapshot) -> tuple[ImageAsset, ...]:
        if row.msg_type in ("FILE", "QUOTE", "CARD") or not row.images:
            self._images.pop(row.native_msg_id, None)
            return ()
        # Cache verified locators, never live element handles or credential-bearing URLs.
        # A screenshot with no stable identity must be captured again on the next edit.
        keys = tuple(
            hashlib.sha256(
                (image.asset_key or image.url).encode("utf-8", "surrogatepass")
            ).digest()
            for image in row.images
            if image.asset_key or image.mode != "screenshot"
        )
        cached = self._images.get(row.native_msg_id)
        if cached is not None and len(keys) == len(row.images) and keys == cached[0]:
            return cached[1]
        assets = []
        for image in row.images:
            try:
                asset = await self._asset(page, image)
            except Exception:
                digest = hashlib.sha256(
                    image.url.encode("utf-8", "surrogatepass")
                ).hexdigest()
                asset = ImageAsset(
                    orig_url="opaque:sha256:" + digest, local_path="", status="failed"
                )
            assets.append(asset)
        result = tuple(assets)
        if len(keys) == len(row.images):
            self._images[row.native_msg_id] = (keys, result)
        else:
            self._images.pop(row.native_msg_id, None)
        return result

    async def _asset(self, page: Page, image: DOMImage) -> ImageAsset:
        endpoint = self._document_origin
        if _origin(page.url) != endpoint:
            raise SourceError("untrusted_document")
        if image.mode == "browser":
            if image.captured is not None:
                return image.captured
            return await _page_local_asset(self._media, page, image, endpoint)
        if image.mode == "http":
            target = _origin(image.url)
            if target != endpoint and target not in self._origins:
                raise SourceError("untrusted_image")
            cookie = referer = ua = None
            if endpoint[0] == target[0] == "https":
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

        @_private_io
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
