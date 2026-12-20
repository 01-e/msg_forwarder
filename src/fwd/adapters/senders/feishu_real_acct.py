"""Persistent, account-isolated Feishu Web sender. Site-specific rules are injected."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import math
import mimetypes
import os
import re
import secrets
import stat
import time
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from importlib import import_module
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, TypeVar, runtime_checkable
from urllib.parse import urlsplit

import structlog

from fwd.domain.masking import mask_secret, mask_text
from fwd.domain.models import (
    ForwardTarget,
    SenderCapabilities,
    SenderType,
    SourceMessage,
)
from fwd.ports.sender_adapter import (
    MutationOutcomeUnknown,
    MutationRejected,
    SendAccountOffline,
    SendOutcomeUnknown,
    SendRejected,
    SendRetryable,
    send_error_summary,
)

if TYPE_CHECKING:
    from playwright.async_api import (
        BrowserContext,
        FilePayload,
        Locator,
        Page,
        Playwright,
    )

_LOG = structlog.get_logger(__name__)
_T = TypeVar("_T")
_LIMIT = 10_485_760
_IMAGE_MIME_TYPES = {
    ".webp": "image/webp",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
    ".avif": "image/avif",
}
_CAPS = SenderCapabilities(
    supports_single_bubble_mixed=True,
    supports_image_upload=True,
    supports_recall=True,
    supports_inline_edit=True,
)


class WebDenied(Exception):
    """Definitive refusal, wrong identity or invalid configuration."""


class DraftDenied(WebDenied):
    """A local pre-publication check failed. Only fixed codes may leave the adapter."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        super().__init__(detail or code.replace("_", " "))


class LoginRequired(Exception):
    """Positive authentication evidence in trusted application chrome."""


def _id(value: object) -> bool:
    return (
        isinstance(value, str)
        and bool(re.fullmatch(r"[\w.@+-]+", value))
        and ".." not in value
        and value != "."
    )


def _origin(url: str) -> str:
    if (
        not isinstance(url, str)
        or "\\" in url
        or any(c.isspace() or not c.isprintable() for c in url)
    ):
        raise ValueError("invalid HTTPS URL")
    parts = urlsplit(url)
    host = parts.hostname
    if (
        parts.scheme != "https"
        or not host
        or parts.username is not None
        or not re.fullmatch(r"[\w.-]+", host, re.ASCII)
    ):
        raise ValueError("invalid HTTPS origin")
    return f"https://{host}" + (
        f":{parts.port}" if parts.port not in (None, 443) else ""
    )


@dataclass(frozen=True, slots=True, kw_only=True, repr=False)
class AccountProfile:
    user_data_dir: Path
    expected_account_id: str

    def __post_init__(self) -> None:
        if (
            not isinstance(self.user_data_dir, Path)
            or self.user_data_dir == Path(".")
            or not _id(self.expected_account_id)
        ):
            raise ValueError("invalid account profile")
        object.__setattr__(self, "user_data_dir", self.user_data_dir.resolve())


@dataclass(frozen=True, slots=True, kw_only=True, repr=False)
class ConversationTarget:
    url: str
    conversation_id: str

    def __post_init__(self) -> None:
        _origin(self.url)
        if not _id(self.conversation_id):
            raise ValueError("invalid conversation identifier")


@dataclass(frozen=True, slots=True, kw_only=True, repr=False)
class FeishuWebUI:
    """Deployment rules from a verified site sample. No built-in Feishu selectors.

    login_panel is scoped to trusted authentication chrome outside chat content.
    empty_draft attests to both empty text and zero staged files. ready_draft
    attests to the completed upload(s). ticket_attr names the next submission's
    correlation token. acknowledged(ticket) selects only server-committed rows
    for that specific submission, including edits. message/tombstone locate
    positive server-backed history by stable ID. Row controls are relative.
    Keep receipt_key stable across restarts and configuration reloads.
    """

    trusted_origins: frozenset[str]
    home_url: str
    login_urls: frozenset[str]
    history_url: Callable[[str], str]
    receipt_key: bytes
    login_panel: str
    account: str
    conversation: str
    identity_attr: str
    muted: str
    separate_bubbles: str
    clear_draft: str
    empty_draft: str
    composer: str
    upload: str
    ready_draft: str
    publish: str | None  # None selects Enter in the composer.
    ticket: str
    ticket_attr: str
    acknowledged: Callable[[str], str]
    message: Callable[[str], str]
    tombstone: Callable[[str], str]
    author_attr: str
    conversation_attr: str
    message_id_attr: str
    edit_open: str
    edit_denied: str
    edit_save: str
    recall_action: str
    recall_denied: str
    file_selection_auto_sends: bool

    def __post_init__(self) -> None:
        origins = frozenset(_origin(url) for url in self.trusted_origins)
        if any(
            urlsplit(url).path not in ("", "/")
            or urlsplit(url).query
            or urlsplit(url).fragment
            for url in self.trusted_origins
        ):
            raise ValueError("expected HTTPS origins")
        object.__setattr__(self, "trusted_origins", origins)
        object.__setattr__(self, "login_urls", frozenset(self.login_urls))
        for url in (self.home_url, *self.login_urls):
            self.trust(url)
        if not isinstance(self.receipt_key, bytes) or len(self.receipt_key) < 32:
            raise ValueError("invalid receipt signing key")

    def trust(self, url: str) -> None:
        try:
            if _origin(url) in self.trusted_origins:
                return
        except ValueError:
            pass
        raise WebDenied("untrusted origin")


@dataclass(frozen=True, slots=True, repr=False)
class Bubble:
    text: str
    files: tuple[FilePayload, ...]


@dataclass(frozen=True, slots=True)
class RootProcess:
    pid: int
    create_time: float


class ContextMemoryProbe(Protocol):
    async def rss(self, root: RootProcess) -> int: ...


@runtime_checkable
class _DraftRecovery(Protocol):
    async def abort_draft(self) -> None: ...


class BrowserSession(Protocol):
    async def start(self) -> None: ...
    async def root_process(self) -> RootProcess: ...
    async def navigate(self, url: str) -> None: ...
    async def identity(self) -> str: ...
    async def conversation(self) -> str: ...
    async def separate_bubbles(self) -> bool: ...
    async def prepare(self, bubble: Bubble) -> None: ...
    async def ticket(self) -> str: ...
    async def publish(self, bubble: Bubble) -> None: ...
    async def confirm(self, ticket: str, account: str, conversation: str) -> str: ...
    async def prepare_edit(self, mid: str, bubble: Bubble) -> None: ...
    async def save_edit(self) -> None: ...
    async def is_recalled(self, mid: str) -> bool: ...
    async def prepare_recall(self, mid: str) -> None: ...
    async def recall(self, mid: str) -> None: ...
    async def confirm_recall(self, mid: str) -> None: ...
    async def close(self) -> bool:
        """Release owned resources and return whether the original root exited."""
        ...


@runtime_checkable
class _SenderPageRecovery(Protocol):
    async def discard_sender_page(self) -> None: ...


@runtime_checkable
class _ConversationNavigator(Protocol):
    async def open_conversation(self, target: ConversationTarget) -> None: ...


class _WebUIConfig(Protocol):
    @property
    def home_url(self) -> str: ...

    @property
    def receipt_key(self) -> bytes: ...

    @property
    def history_url(self) -> Callable[[str], str]: ...

    def trust(self, url: str) -> None: ...


class BrowserSessionFactory(Protocol):
    async def create(self, profile: AccountProfile, ui: _WebUIConfig) -> BrowserSession:
        """Return an unstarted handle. All resource acquisition belongs in start()."""
        ...


@runtime_checkable
class _SessionFactoryProvider(Protocol):
    def session_factory(self) -> BrowserSessionFactory: ...


# psutil ships without inline types. Keep its dynamic interface at this boundary.
_psutil = import_module("psutil")


def _find_root(directory: Path, launch_tag: str) -> RootProcess | None:
    """Match this launch and profile among our descendants, excluding renderers."""
    matches = []
    for proc in _psutil.Process().children(recursive=True):
        try:
            args = proc.cmdline()
            if launch_tag not in args or any(arg.startswith("--type=") for arg in args):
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
        raise RuntimeError("ambiguous browser ownership")
    return matches[0] if matches else None


def _exited(root: RootProcess) -> bool:
    try:
        return bool(_psutil.Process(root.pid).create_time() != root.create_time)
    except _psutil.NoSuchProcess:
        return True


class PsutilMemoryProbe:
    @staticmethod
    def _measure(root: RootProcess) -> int:
        process = _psutil.Process(root.pid)
        if process.create_time() != root.create_time:
            raise RuntimeError("stale process identity")
        sizes: dict[tuple[int, float], int] = {}
        for proc in (process, *process.children(recursive=True)):
            key = proc.pid, proc.create_time()
            if key not in sizes:
                sizes[key] = proc.memory_info().rss
                if not proc.is_running():
                    raise RuntimeError("process tree changed")
        if not process.is_running():
            raise RuntimeError("stale process identity")
        return sum(sizes.values())

    async def rss(self, root: RootProcess) -> int:
        return await asyncio.to_thread(self._measure, root)


class PlaywrightSessionFactory:
    async def create(self, profile: AccountProfile, ui: _WebUIConfig) -> BrowserSession:
        if not isinstance(ui, FeishuWebUI):
            raise WebDenied()
        return PlaywrightSession(profile, ui)


class _SharedTab(Protocol):
    async def start(self, timeout: float) -> Page: ...
    async def release(self, timeout: float) -> None: ...
    async def root_identity(self) -> tuple[int, float]: ...
    async def rotate(self, timeout: float) -> None: ...
    async def close(self, timeout: float) -> bool: ...


def _safe_browser_error(exc: Exception) -> str:
    headline = str(exc).partition("\n")[0]
    headline = re.sub(r"https?://\S+|<[^>]+>.*|(?:[A-Za-z]:[\\/]|/)[^\s]+", "[private]", headline)
    if re.fullmatch(r"[\w.+/-]+", headline):
        headline = mask_secret(headline)
    return f"{type(exc).__name__}: {mask_text(headline)[:400]}"


class _PersistentBrowser:
    def __init__(self, profile: AccountProfile, *, shared_tab: _SharedTab | None = None) -> None:
        self.profile = profile
        self.shared_tab = shared_tab
        self.driver: Playwright | None = None
        self.context: BrowserContext | None = None
        self.page: Page
        self.root: RootProcess | None = None
        self._driver_start: asyncio.Task[Playwright] | None = None
        self._launch_tag = "--fwd-session=" + secrets.token_hex(16)
        self._launching = False

    async def start(self) -> None:
        if self.shared_tab is not None:
            self.page = await self.shared_tab.start(30.0)
            return
        from playwright.async_api import async_playwright

        # Retain ownership if cancellation arrives during the driver handshake.
        self._driver_start = asyncio.create_task(async_playwright().start())
        self.driver = await asyncio.shield(self._driver_start)
        self._launching = True
        self.context = await self.driver.chromium.launch_persistent_context(
            self.profile.user_data_dir, headless=True, locale="zh-CN", args=[self._launch_tag]
        )
        self.page = await self.context.new_page()

    async def root_process(self) -> RootProcess:
        if self.shared_tab is not None:
            return RootProcess(*(await self.shared_tab.root_identity()))
        if self.root is None:
            self.root = await asyncio.to_thread(
                _find_root, self.profile.user_data_dir, self._launch_tag
            )
        if self.root is None:
            raise RuntimeError("browser identity unavailable")
        return self.root

    async def close(self) -> bool:
        if self.shared_tab is not None:
            return await self.shared_tab.close(30.0)
        if self.driver is None and self._driver_start is not None:
            try:
                self.driver = await asyncio.shield(self._driver_start)
            except Exception:
                return True  # No persistent context launch was requested.
        try:
            if self._launching and self.root is None:
                try:
                    await self.root_process()
                except Exception:
                    pass
            if self.context is not None:
                await self.context.close()
        finally:
            if self.driver is not None:
                await self.driver.stop()
        if not self._launching:
            return True
        if self.root is not None:
            return await asyncio.to_thread(_exited, self.root)
        # A failed launch can be retried when the driver is stopped and this
        # launch has no surviving root. An unidentified open context is isolated.
        return (
            self.context is None
            and await asyncio.to_thread(
                _find_root, self.profile.user_data_dir, self._launch_tag
            )
            is None
        )

class PlaywrightSession(_PersistentBrowser):
    def __init__(self, profile: AccountProfile, ui: FeishuWebUI) -> None:
        super().__init__(profile)
        self.ui = ui
        self._chat = ""

    def _loc(self, selector: str) -> Locator:
        self.ui.trust(self.page.url)
        return self.page.locator(selector)

    async def navigate(self, url: str) -> None:
        self.ui.trust(url)
        await self.page.goto(url, wait_until="domcontentloaded")
        self.ui.trust(self.page.url)

    async def identity(self) -> str:
        ui = self.ui
        ui.trust(self.page.url)
        location = self.page.url.partition("?")[0].partition("#")[0]
        if location in ui.login_urls or await self._loc(ui.login_panel).is_visible():
            raise LoginRequired()
        value = await self._loc(ui.account).get_attribute(ui.identity_attr)
        if not value:
            raise RuntimeError("identity unavailable")
        return value

    async def conversation(self) -> str:
        value = await self._loc(self.ui.conversation).get_attribute(
            self.ui.identity_attr
        )
        if not value:
            raise RuntimeError("conversation unavailable")
        self._chat = value
        return value

    async def separate_bubbles(self) -> bool:
        return await self._loc(self.ui.separate_bubbles).is_visible()

    async def _draft(self, bubble: Bubble, *, edit: bool) -> None:
        ui = self.ui
        if not await self._loc(ui.empty_draft).is_visible():
            await self._loc(ui.clear_draft).click()
        await self._loc(ui.empty_draft).wait_for()
        if bubble.text:
            await self._loc(ui.composer).fill(bubble.text)
        if bubble.files:
            if not ui.file_selection_auto_sends:
                await self._loc(ui.upload).set_input_files(list(bubble.files))
            elif edit:
                raise WebDenied()
        if not (bubble.files and ui.file_selection_auto_sends):
            await self._loc(ui.ready_draft).wait_for()

    async def prepare(self, bubble: Bubble) -> None:
        if await self._loc(self.ui.muted).is_visible():
            raise WebDenied()
        await self._draft(bubble, edit=False)

    async def ticket(self) -> str:
        ui = self.ui
        token = await self._loc(ui.ticket).get_attribute(ui.ticket_attr)
        if (
            not token
            or not _id(token)
            or await self._loc(ui.acknowledged(token)).count()
        ):
            raise RuntimeError("submission correlation unavailable")
        return token

    async def publish(self, bubble: Bubble) -> None:
        ui = self.ui
        if ui.file_selection_auto_sends and bubble.files:
            await self._loc(ui.upload).set_input_files(list(bubble.files))
        elif ui.publish is None:
            await self._loc(ui.composer).press("Enter")
        else:
            await self._loc(ui.publish).click()

    async def _row_id(self, row: Locator, account: str, conversation: str) -> str:
        await row.wait_for(state="attached")
        if (
            await row.get_attribute(self.ui.author_attr) != account
            or await row.get_attribute(self.ui.conversation_attr) != conversation
        ):
            raise WebDenied()
        mid = await row.get_attribute(self.ui.message_id_attr)
        if not mid or not _id(mid):
            raise RuntimeError("missing stable ID")
        return mid

    async def confirm(self, ticket: str, account: str, conversation: str) -> str:
        return await self._row_id(
            self._loc(self.ui.acknowledged(ticket)), account, conversation
        )

    async def _owned_row(self, mid: str, *, tombstone: bool = False) -> Locator:
        rule = self.ui.tombstone if tombstone else self.ui.message
        row = self._loc(rule(mid))
        if await self._row_id(row, self.profile.expected_account_id, self._chat) != mid:
            raise WebDenied()
        return row

    async def prepare_edit(self, mid: str, bubble: Bubble) -> None:
        row = await self._owned_row(mid)
        if await row.locator(self.ui.edit_denied).is_visible() or (
            bubble.files and self.ui.file_selection_auto_sends
        ):
            raise WebDenied()
        await row.locator(self.ui.edit_open).click()
        await self._draft(bubble, edit=True)

    async def save_edit(self) -> None:
        await self._loc(self.ui.edit_save).click()

    async def is_recalled(self, mid: str) -> bool:
        if not await self._loc(self.ui.tombstone(mid)).count():
            return False
        await self._owned_row(mid, tombstone=True)
        return True

    async def prepare_recall(self, mid: str) -> None:
        row = await self._owned_row(mid)
        if await row.locator(self.ui.recall_denied).is_visible():
            raise WebDenied()

    async def recall(self, mid: str) -> None:
        await self._loc(self.ui.message(mid)).locator(self.ui.recall_action).click()

    async def confirm_recall(self, mid: str) -> None:
        await self._owned_row(mid, tombstone=True)


def _read_files(root: Path, message: SourceMessage) -> Bubble:
    files: list[FilePayload] = []
    if not message.raw_text and not message.image_assets:
        raise WebDenied()
    for index, asset in enumerate(message.image_assets):
        if asset.status.strip().lower() != "ok" or not asset.local_path.strip():
            raise WebDenied()
        path = (root / asset.local_path).resolve(strict=True)
        path.relative_to(root)
        info = path.stat()
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= _LIMIT:
            raise WebDenied()
        flags = (
            os.O_RDONLY
            | getattr(os, "O_BINARY", 0)
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
        )
        with os.fdopen(os.open(path, flags), "rb") as stream:
            opened = os.fstat(stream.fileno())
            current = path.resolve(strict=True)
            current.relative_to(root)
            if not os.path.samestat(info, opened) or not os.path.samestat(
                opened, current.stat()
            ):
                raise WebDenied()
            if os.path.isdir("/proc/self/fd"):
                Path(f"/proc/self/fd/{stream.fileno()}").resolve(
                    strict=True
                ).relative_to(root)
            data = stream.read(_LIMIT + 1)
            if len(data) != info.st_size:
                raise WebDenied()
        mime = _IMAGE_MIME_TYPES.get(path.suffix.lower())
        if mime is None:
            mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        files.append(
            {
                "name": f"image-{index + 1}{path.suffix}",
                "mimeType": mime,
                "buffer": data,
            }
        )
    return Bubble(message.raw_text, tuple(files))


def _image_digests(bubble: Bubble) -> tuple[str, ...]:
    return tuple(hashlib.sha256(file["buffer"]).hexdigest() for file in bubble.files)


@dataclass(frozen=True, slots=True, repr=False)
class _Receipt:
    chat: str
    ids: list[str]
    split_images: tuple[str, ...] = ()


def _receipt(
    key: bytes, target: ForwardTarget, chat: str, ids: list[str], *, split_images: tuple[str, ...] = (),
) -> str:
    fields: list[object] = [target.sender_account_id, target.target_id, chat, ids]
    if split_images:
        fields.append(split_images)
    body = json.dumps(
        fields,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    payload = ("v2." if split_images else "v1.") + body
    return hmac.digest(key, payload.encode(), "sha256").hex() + "." + payload


def _decode(key: bytes, target: ForwardTarget, receipt: str) -> _Receipt:
    signature, version, body = receipt.split(".", 2)
    expected = hmac.digest(key, (version + "." + body).encode(), "sha256").hex()
    if version not in ("v1", "v2") or not hmac.compare_digest(expected, signature):
        raise WebDenied()
    fields = json.loads(body)
    if not isinstance(fields, list) or len(fields) != (5 if version == "v2" else 4):
        raise WebDenied()
    account, tid, chat, ids = fields[:4]
    if (
        account != target.sender_account_id
        or tid != target.target_id
        or not _id(chat)
        or not isinstance(ids, list)
        or not ids
        or not all(_id(mid) for mid in ids)
        or len(set(ids)) != len(ids)
    ):
        raise WebDenied()
    images = fields[4] if version == "v2" else []
    if version == "v2" and (
        not isinstance(images, list)
        or not images
        or len(ids) != len(images) + 1
        or not all(isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest) for digest in images)
    ):
        raise WebDenied()
    return _Receipt(chat, ids, tuple(images))


@dataclass(slots=True, repr=False)
class _Account:
    profile: AccountProfile
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    session: BrowserSession | None = None
    restart: bool = False
    isolated: bool = False


@dataclass(slots=True)
class _Operation:
    account: _Account
    possible: bool = False
    stage: str = "preflight"
    step: str = ""
    leased_session: BrowserSession | None = None


class FeishuRealAccountSender:
    def __init__(
        self,
        *,
        accounts: Mapping[str, AccountProfile],
        targets: Mapping[tuple[str, str], ConversationTarget],
        retired_targets: Mapping[tuple[str, str], ConversationTarget] | None = None,
        ui: _WebUIConfig,
        media_root: Path,
        factory: BrowserSessionFactory | None = None,
        memory_probe: ContextMemoryProbe | None = None,
        memory_limit_bytes: int = 1_610_612_736,
        idle_check_s: float = 30.0,
        bubble_interval_s: float = 1.5,
        timeout_s: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        wait_for_profile: Callable[[Path], Awaitable[None]] | None = None,
    ) -> None:
        for n in (memory_limit_bytes, idle_check_s, bubble_interval_s, timeout_s):
            if (
                isinstance(n, bool)
                or not isinstance(n, (int, float))
                or not math.isfinite(n)
                or n <= 0
            ):
                raise ValueError("invalid numeric configuration")
        self._accounts: dict[str, _Account] = {}
        for key, profile in accounts.items():
            path = profile.user_data_dir
            if not _id(key) or any(
                path.is_relative_to(other.profile.user_data_dir)
                or other.profile.user_data_dir.is_relative_to(path)
                for other in self._accounts.values()
            ):
                raise ValueError("invalid or overlapping account configuration")
            self._accounts[key] = _Account(profile)
        self._targets = dict(targets)
        self._retired_targets = dict(retired_targets or {})
        for (tid, key), dest in self._targets.items():
            if key not in self._accounts or not _id(tid):
                raise ValueError("invalid route")
            ui.trust(dest.url)
        self._ui = ui
        self._root = media_root.resolve()
        if factory is None:
            factory = (
                ui.session_factory()
                if isinstance(ui, _SessionFactoryProvider)
                else PlaywrightSessionFactory()
            )
        self._factory = factory
        self._probe = memory_probe if memory_probe is not None else PsutilMemoryProbe()
        self._limit = memory_limit_bytes
        self._idle = idle_check_s
        self._interval = bubble_interval_s
        self._timeout = timeout_s
        self._clock = clock
        self._sleep = sleep
        self._wait_for_profile = wait_for_profile
        self._watcher: asyncio.Task[None] | None = None
        self._closed = False

    @property
    def capabilities(self) -> SenderCapabilities:
        return _CAPS

    async def _stop(self, account: _Account) -> None:
        session = account.session
        if session is None:
            return
        account.isolated = True
        try:
            async with asyncio.timeout(self._timeout):
                if await session.close():
                    account.session = None
                    account.isolated = False
                    account.restart = False
        except Exception:
            pass
        if account.isolated:
            _LOG.warning(mask_text("browser exit unconfirmed"))

    async def _open(self, account: _Account) -> BrowserSession:
        if account.isolated:
            raise WebDenied()
        if account.session is None:
            session = await self._factory.create(account.profile, self._ui)
            account.session = session
            try:
                await session.start()
            except BaseException:
                await self._stop(account)
                raise
            if self._watcher is None and not self._closed:
                self._watcher = asyncio.create_task(self._watch())
        elif isinstance(account.session, _PersistentBrowser) and account.session.shared_tab is not None:
            await account.session.start()
        return account.session

    async def _release(self, account: _Account) -> None:
        session = account.session
        if isinstance(session, _PersistentBrowser) and session.shared_tab is not None:
            await session.shared_tab.release(self._timeout)

    async def _sample(self, account: _Account) -> None:
        session = account.session
        if session is None or account.isolated:
            return
        try:
            root = await session.root_process()
            rss = await self._probe.rss(root)
            if session is account.session and rss > self._limit:
                account.restart = True
        except Exception:
            _LOG.warning(mask_text("browser memory sample unavailable"))

    async def _maintain(self, account: _Account, budget: float) -> None:
        try:
            async with asyncio.timeout(budget):
                await self._sample(account)
                if account.restart and not account.isolated and not self._closed:
                    session = account.session
                    if isinstance(session, _PersistentBrowser) and session.shared_tab is not None:
                        await session.shared_tab.rotate(self._timeout)
                        account.restart = False
                        return
                    await self._stop(account)
                    session = await self._open(account)
                    try:
                        await self._home(session, account)
                        await self._identity(session, account)
                    except BaseException:
                        await self._stop(account)
                        raise
        except Exception:
            _LOG.warning(mask_text("browser maintenance deferred"))

    async def run_idle_memory_check(self) -> None:
        async def check(account: _Account) -> None:
            if self._closed or account.session is None or account.isolated:
                return
            if account.lock.locked():
                async with asyncio.timeout(self._timeout):
                    await self._sample(account)
            else:
                async with account.lock:
                    await self._maintain(account, self._timeout)

        results = await asyncio.gather(
            *(check(a) for a in self._accounts.values()), return_exceptions=True
        )
        if any(isinstance(result, Exception) for result in results):
            _LOG.warning(mask_text("idle browser sample unavailable"))

    async def _watch(self) -> None:
        while not self._closed:
            await self._sleep(self._idle)
            await self.run_idle_memory_check()
            await asyncio.sleep(0)

    async def close(self) -> None:
        self._closed = True
        if self._watcher is not None:
            self._watcher.cancel()
            await asyncio.gather(self._watcher, return_exceptions=True)
            self._watcher = None

        async def stop(account: _Account) -> None:
            async with account.lock:
                await self._stop(account)

        await asyncio.gather(*(stop(account) for account in self._accounts.values()))

    @staticmethod
    async def _identity(session: BrowserSession, account: _Account) -> None:
        if await session.identity() != account.profile.expected_account_id:
            raise WebDenied()

    async def _verify(
        self, session: BrowserSession, account: _Account, chat: str
    ) -> None:
        await self._identity(session, account)
        if await session.conversation() != chat:
            raise WebDenied()

    async def _discard_failed_page(self, op: _Operation) -> None:
        session = op.leased_session
        if not (
            isinstance(session, _PersistentBrowser)
            and session.shared_tab is not None
            and isinstance(session, _SenderPageRecovery)
            and (op.step.startswith("recall_") or op.stage == "publication")
        ):
            return
        try:
            # Still inside the account lock and the sender's navigation lease.
            async with asyncio.timeout(2):
                await session.discard_sender_page()
        except Exception as exc:
            _LOG.warning("Feishu sender page cleanup failed", step=op.step,
                         error_type=type(exc).__name__)

    async def _operation(
        self,
        target: ForwardTarget,
        action: Callable[[_Operation], Awaitable[_T]],
        *,
        mutation: bool,
    ) -> _T:
        account = self._accounts.get(target.sender_account_id)
        if (
            self._closed
            or account is None
            or target.sender_type != SenderType.FEISHU_REAL_ACCOUNT
        ):
            raise (MutationRejected if mutation else SendRejected)("preflight: route")
        op = _Operation(account)
        async with account.lock:
            if self._wait_for_profile is not None:
                await self._wait_for_profile(account.profile.user_data_dir)
            deadline = self._clock() + self._timeout
            try:
                async with asyncio.timeout(self._timeout):
                    if self._closed or account.isolated:
                        raise WebDenied()
                    result = await action(op)
            except asyncio.CancelledError:
                await self._discard_failed_page(op)
                raise
            except Exception as exc:
                await self._discard_failed_page(op)
                if op.possible:
                    failure: Exception = (
                        MutationOutcomeUnknown if mutation else SendOutcomeUnknown
                    )(op.stage + ": unconfirmed")
                elif isinstance(exc, WebDenied):
                    if not mutation and isinstance(exc, DraftDenied):
                        failure = SendRejected("draft: " + exc.code)
                        _LOG.warning("Feishu draft rejected", reason=send_error_summary(failure))
                    else:
                        failure = (MutationRejected if mutation else SendRejected)(
                            op.stage + ": rejected"
                        )
                elif mutation:
                    failure = MutationOutcomeUnknown(op.stage + ": unavailable")
                elif isinstance(exc, LoginRequired):
                    failure = SendAccountOffline(op.stage + ": authentication required")
                else:
                    _LOG.warning("Feishu Web send unavailable", stage=mask_text(op.stage),
                                 error=_safe_browser_error(exc))
                    failure = SendRetryable(op.stage + ": unavailable")
                if mutation:
                    _LOG.warning(
                        "Feishu Web mutation unavailable", stage=op.stage, step=op.step,
                        outcome="rejected" if isinstance(failure, MutationRejected) else "unconfirmed",
                        error_type=type(exc).__name__,
                    )
                elif op.stage == "publication":
                    _LOG.warning("Feishu publication unconfirmed", step=op.step,
                                 error_type=type(exc).__name__)
            else:
                if account.session is not None:
                    await self._maintain(account, max(0, deadline - self._clock()))
                return result
            finally:
                await self._release(account)
            raise failure

    async def _payload(self, message: SourceMessage) -> Bubble:
        if not message.image_assets:
            if not message.raw_text:
                raise WebDenied()
            return Bubble(message.raw_text, ())
        try:
            return await asyncio.to_thread(_read_files, self._root, message)
        except (OSError, ValueError, RuntimeError):
            pass
        raise WebDenied()

    async def _home(self, session: BrowserSession, account: _Account) -> None:
        if isinstance(session, _ConversationNavigator):
            for (_, key), dest in self._targets.items():
                if self._accounts[key] is account:
                    await session.open_conversation(dest)
                    return
            raise WebDenied()
        await session.navigate(self._ui.home_url)

    async def _visit(self, op: _Operation, dest: ConversationTarget) -> BrowserSession:
        op.stage = "navigation"
        self._ui.trust(dest.url)
        session = await self._open(op.account)
        op.leased_session = session
        await self._sample(op.account)
        if isinstance(session, _ConversationNavigator):
            await session.open_conversation(dest)
        else:
            await session.navigate(dest.url)
        await self._verify(session, op.account, dest.conversation_id)
        return session

    async def _prepare_send(
        self, op: _Operation, dest: ConversationTarget, session: BrowserSession, bubble: Bubble,
    ) -> tuple[BrowserSession, str]:
        rebuilt = False
        while True:
            op.stage = "draft"
            try:
                await self._verify(session, op.account, dest.conversation_id)
                await session.prepare(bubble)
                ticket = await session.ticket()
                await self._verify(session, op.account, dest.conversation_id)
                return session, ticket
            except (Exception, asyncio.CancelledError) as exc:
                if isinstance(session, _DraftRecovery):
                    with suppress(Exception):
                        async with asyncio.timeout(3):
                            await session.abort_draft()
                if isinstance(exc, WebDenied) and not isinstance(exc, DraftDenied):
                    raise DraftDenied("identity_changed") from None
                if (
                    rebuilt or op.possible or not isinstance(exc, DraftDenied)
                    or exc.code not in {
                        "editor_not_ready", "placeholder_missing", "send_button_disabled",
                        "existing_draft", "upload_modal_present",
                    }
                    or not isinstance(session, _PersistentBrowser) or session.shared_tab is None
                    or not isinstance(session, _SenderPageRecovery)
                ):
                    raise
                rebuilt = True
                tenant = _origin(session.page.url)
                _LOG.warning("Feishu rebuilding sender before publication", reason=exc.code)
                async with asyncio.timeout(2):
                    await session.discard_sender_page()
                await self._release(op.account)
                # Keep the account lock. Reacquire a page through the pool and
                # verify the original destination before staging anything again.
                try:
                    session = await self._visit(op, dest)
                    if not isinstance(session, _PersistentBrowser) or _origin(session.page.url) != tenant:
                        raise WebDenied()
                except WebDenied:
                    raise DraftDenied("identity_changed") from None

    async def send(self, target: ForwardTarget, message: SourceMessage) -> str:
        async def receipt(op: _Operation) -> str:
            dest = self._targets.get((target.target_id, target.sender_account_id))
            if dest is None:
                raise WebDenied()
            payload = await self._payload(message)
            session = await self._visit(op, dest)
            bubbles = [payload]
            split_images: tuple[str, ...] = ()
            if payload.files and await session.separate_bubbles():
                bubbles = [Bubble(payload.text, ())] if payload.text else []
                bubbles.extend(Bubble("", (file,)) for file in payload.files)
                if payload.text:
                    split_images = await asyncio.to_thread(_image_digests, payload)
            ids: list[str] = []
            for bubble in bubbles:
                if ids:
                    await self._sleep(self._interval)
                session, ticket = await self._prepare_send(op, dest, session, bubble)
                op.stage = "publication"
                op.possible = True
                op.step = "publish_click"
                await session.publish(bubble)
                op.step = "publish_confirm"
                mid = await session.confirm(
                    ticket, op.account.profile.expected_account_id, dest.conversation_id
                )
                if not _id(mid) or mid in ids:
                    raise RuntimeError("ambiguous receipt")
                ids.append(mid)
            return _receipt(self._ui.receipt_key, target, dest.conversation_id, ids, split_images=split_images)

        return await self._operation(target, receipt, mutation=False)

    def _history(
        self, target: ForwardTarget, receipt: str
    ) -> tuple[ConversationTarget, _Receipt]:
        try:
            decoded = _decode(self._ui.receipt_key, target, receipt)
            chat = decoded.chat
            dest = self._retired_targets.get((target.sender_account_id, chat))
            if dest is None:
                dest = ConversationTarget(url=self._ui.history_url(chat), conversation_id=chat)
            self._ui.trust(dest.url)
            return dest, decoded
        except Exception:
            pass
        raise WebDenied()

    async def edit(
        self, target: ForwardTarget, downstream_msg_id: str, message: SourceMessage
    ) -> None:
        async def apply(op: _Operation) -> None:
            op.stage = "edit receipt"
            dest, receipt = self._history(target, downstream_msg_id)
            payload = await self._payload(message)
            if len(receipt.ids) != 1:
                if (
                    not receipt.split_images or not payload.text
                    or await asyncio.to_thread(_image_digests, payload) != receipt.split_images
                ):
                    raise WebDenied()
                payload = Bubble(payload.text, ())
            session = await self._visit(op, dest)
            op.stage = "edit"
            if (
                payload.files
                and (payload.text or len(payload.files) > 1)
                and await session.separate_bubbles()
            ):
                raise WebDenied()
            mid = receipt.ids[0]
            await session.prepare_edit(mid, payload)
            ticket = await session.ticket()
            await self._verify(session, op.account, dest.conversation_id)
            op.possible = True
            await session.save_edit()
            if (
                await session.confirm(
                    ticket, op.account.profile.expected_account_id, dest.conversation_id
                )
                != mid
            ):
                raise RuntimeError("unconfirmed edit")

        await self._operation(target, apply, mutation=True)

    async def recall(self, target: ForwardTarget, downstream_msg_id: str) -> None:
        async def withdraw(op: _Operation) -> None:
            op.stage = "recall receipt"
            op.step = "recall_receipt"
            dest, receipt = self._history(target, downstream_msg_id)
            op.step = "recall_navigation"
            session = await self._visit(op, dest)
            op.stage = "recall"
            rejected = False
            for mid in receipt.ids:
                op.step = "recall_verify"
                await self._verify(session, op.account, dest.conversation_id)
                op.step = "recall_probe"
                if await session.is_recalled(mid):
                    continue
                try:
                    op.step = "recall_menu"
                    await session.prepare_recall(mid)
                except WebDenied:
                    rejected = True
                    continue
                op.step = "recall_recheck"
                await self._verify(session, op.account, dest.conversation_id)
                op.possible = True
                op.step = "recall_click"
                await session.recall(mid)
                op.step = "recall_confirm"
                await session.confirm_recall(mid)
                op.possible = False
            if rejected:
                op.step = "recall_menu_denied"
                raise WebDenied()

        await self._operation(target, withdraw, mutation=True)

    async def check_account_online(self, sender_account_id: str) -> bool:
        account = self._accounts.get(sender_account_id)
        if account is None or self._closed:
            return False
        async with account.lock:
            try:
                async with asyncio.timeout(self._timeout):
                    if self._closed:
                        return False
                    session = await self._open(account)
                    await self._home(session, account)
                    await self._identity(session, account)
                    return True
            except Exception:
                return False
            finally:
                await self._release(account)
