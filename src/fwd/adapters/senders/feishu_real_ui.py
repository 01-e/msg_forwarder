"""Site-specific browser operations for the Feishu real-account sender."""

from __future__ import annotations

import hashlib
import re
import secrets
from asyncio import CancelledError, sleep, timeout
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

import structlog
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from fwd.adapters.feishu_dom import (
    CHAT,
    DRAFT,
    EDITOR,
    GENERIC_ORIGINS,
    LOGIN,
    ROWS,
    SCROLLER,
    SEND,
    TITLE,
    TRIGGER,
    RowEvidence,
    feishu_origin,
    inspect_chat,
    messenger_url,
    native_id,
    script,
    seek_row,
    select_chat,
)
from fwd.adapters.senders.feishu_real_acct import (
    AccountProfile,
    BrowserSession,
    BrowserSessionFactory,
    Bubble,
    ConversationTarget,
    DraftDenied,
    LoginRequired,
    WebDenied,
    _PersistentBrowser,
    _SharedTab,
    _WebUIConfig,
)
from fwd.adapters.sources.feishu_web_source import FeishuBrowserTab

if TYPE_CHECKING:
    from playwright.async_api import JSHandle, Locator, Page

_LOG = structlog.get_logger(__name__)
_POST = ".lark__editor-container--post"
_EXPAND = ".open-inner-editor button"
_MORE = ".toolbar-item-more-button button"
_MORE_IMAGE = '.editor-more-panel .list-item:has(svg[data-icon="ImageOutlined"])'
_DIRECT_IMAGE = '.lark__editor--toolbar button:has(svg[data-icon="ImageOutlined"])'
_UPLOAD_MODAL = ".file-upload-reconfirm-modal"
_PLACEHOLDER = ".editor__custom--placeholder"
_REEDIT = ".lark__editor--reedit"
_MENU = ".message-menu-item[role='menuitem']"
_DRAFT_CONTROL_S = 5.0
_IMAGE_PREVIEW_S = 8.0
_RECALL_MENU_S = 4.0
_RECALL_CLICK_S = 3.0
_RECALL_CONFIRM_S = 5.0
_INLINE_CAPTION = r"""editor => {
    const lines = [...editor.querySelectorAll(":scope > .ace-line")];
    const image = lines.findIndex(line => line.querySelector("img"));
    if (image < 0) return null;
    const read = line => line.innerText.replace(/\r\n?/g, "\n")
        .replace(/[\u200b-\u200d\u2060\ufeff]/g, "");
    // Image lines and the trailing caret line can contain layout breaks.
    if (lines.slice(image).some(line => /[^\n]/.test(read(line)))) return null;
    return lines.slice(0, image).map(read).join("\n");
}"""
_WATCH = script(
    "button, option",
    r"""
    const {chat, account, mid, version, cid, expectedText, files} = option;
    const before = readRows(chat);
    const baseline = new Set(before.map(({info}) => info.id));
    const baselineCids = new Set(before.map(({info}) => info.cid));
    const temporary = new Map();
    let clicked = false, result = null, invalid = false;
    let committedCount = 0, correlatedCount = 0, lastLocal = null, lastCommitted = null;
    const counts = (value, count) => ({
        text_length: value.length, line_feeds: (value.match(/\n/g) ?? []).length, media_count: count
    });
    const expected = counts(expectedText, files);
    const measure = row => {
        const mediaCount = media(row).length;
        const rendered = text(body(row)).replace(/\r\n?/g, "\n");
        // Extra trailing breaks count as padding only when each carries a zero-width marker.
        const textMatches = files && expectedText ? rendered === expectedText :
            rendered.startsWith(expectedText) &&
            /^[\u200b\u2060\ufeff]*(?:\n[\u200b\u2060\ufeff]+)*$/.test(rendered.slice(expectedText.length));
        return {...counts(rendered, mediaCount), text_matches: textMatches, media_matches: mediaCount === files};
    };
    const certify = (candidates, observed = candidates) => {
        committedCount = observed.length;
        correlatedCount = candidates.length;
        const candidate = candidates[0];
        const sample = candidate ?? observed.at(-1);
        lastCommitted = sample ? measure(sample.row) : null;
        if (candidates.length > 1) invalid = true;
        else if (candidate && lastCommitted.text_matches && lastCommitted.media_matches) result = candidate.info.id;
    };

    const scan = () => {
        if (!clicked || invalid) return;
        const current = evidence();
        if (current.login || !current.online || (current.chat && current.chat !== chat) ||
            (current.account && current.account !== account)) {
            invalid = true;
            return;
        }
        if (current.chat !== chat || current.account !== account || !current.scroll) return;
        const rows = readRows(chat).filter(({info}) => info.author === account);
        if (mid) {
            certify(rows.filter(({info}) => info.id === mid && info.cid === cid &&
                info.committed && !info.editing && !info.recall && info.editTime !== null &&
                (info.version ?? 0) > version));
            return;
        }
        for (const {row, info} of rows) {
            if (info.local && info.cid === info.id && !ID(info.id) && !baseline.has(info.id) &&
                !baselineCids.has(info.cid) && !temporary.has(info.cid)) {
                // The optimistic bubble may render before its text or preview is mounted.
                temporary.set(info.cid, row);
                lastLocal = measure(row);
            }
        }
        if (temporary.size > 1) {
            invalid = true;
            return;
        }
        const committed = rows.filter(({info}) =>
            info.committed && !baseline.has(info.id) && !info.recall);
        const replacements = committed.filter(({row, info}) => {
            const pending = temporary.get(info.cid);
            return pending && !pending.isConnected && row !== pending;
        });
        certify(replacements, committed);
    };
    const mark = () => { clicked = true; scan(); };
    button.addEventListener("click", mark, {capture: true, once: true});
    const observer = new MutationObserver(scan);
    observer.observe(document.documentElement, {
        subtree: true, childList: true, attributes: true, characterData: true
    });
    return {
        read() {
            scan();
            return invalid ? {ok: false} : result ? {ok: true, id: result} : false;
        },
        diagnostics() {
            return {clicked, invalid, temporary_count: temporary.size,
                committed_candidate_count: committedCount, correlated_candidate_count: correlatedCount,
                expected, last_local: lastLocal, last_committed: lastCommitted};
        },
        close() {
            observer.disconnect();
            button.removeEventListener("click", mark, true);
        }
    };
    """,
)
_MESSAGE = script(
    "parameters",
    """
    const current = evidence();
    if (current.chat !== parameters.chat || current.account !== parameters.account) return null;
    const rows = readRows(current.chat).filter(({info}) =>
        info.id === parameters.id && info.author === parameters.account && info.committed
    );
    return rows.length === 1 ? rows[0].info : null;
    """,
)


def _normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _publication_text(text: str) -> str:
    # Feishu drops leading empty lines when it publishes the draft.
    return _normalize_newlines(text).lstrip("\n")


@asynccontextmanager
async def _draft_step(name: str, seconds: float = _DRAFT_CONTROL_S) -> AsyncIterator[None]:
    try:
        async with timeout(seconds):
            yield
    except (TimeoutError, PlaywrightTimeoutError):
        raise PlaywrightTimeoutError(f"Feishu draft timed out during {name}") from None


@dataclass(frozen=True, slots=True, kw_only=True, repr=False)
class PlaywrightFeishuWebUI:
    """Production UI configuration for the verified, application-driven flow."""

    trusted_origins: frozenset[str]
    home_url: str
    history_url: Callable[[str], str]
    receipt_key: bytes

    def __post_init__(self) -> None:
        if not isinstance(self.receipt_key, bytes) or len(self.receipt_key) < 32:
            raise ValueError("invalid receipt signing key")
        if not self.trusted_origins or any(
            origin != feishu_origin(origin) for origin in self.trusted_origins
        ):
            raise ValueError("invalid Feishu trusted origin")
        self.trust(self.home_url)

    def session_factory(self) -> BrowserSessionFactory:
        return _ProductionSessionFactory()

    def trust(self, url: str) -> None:
        try:
            if feishu_origin(messenger_url(url)) in self.trusted_origins:
                return
        except ValueError:
            pass
        raise WebDenied("untrusted Feishu messenger URL")


class _ProductionSessionFactory:
    async def create(self, profile: AccountProfile, ui: _WebUIConfig) -> BrowserSession:
        if not isinstance(ui, PlaywrightFeishuWebUI):
            raise WebDenied()
        return PlaywrightFeishuSession(profile, ui, shared_tab=FeishuBrowserTab(profile.user_data_dir))


@dataclass(slots=True, repr=False)
class _Draft:
    bubble: Bubble
    button: Locator
    expected_text: str
    prior: RowEvidence | None = None
    image_scope: Locator | None = None


@dataclass(slots=True, repr=False)
class _Confirmation:
    token: str
    handle: JSHandle


class PlaywrightFeishuSession(_PersistentBrowser):
    """Execute Feishu operations in one account's persistent browser context."""

    def __init__(
        self,
        profile: AccountProfile,
        ui: PlaywrightFeishuWebUI,
        *,
        confirmation_ms: int = 12000,
        shared_tab: _SharedTab | None = None,
    ) -> None:
        super().__init__(profile, shared_tab=shared_tab)
        self.ui = ui
        self._chat = ""
        self._tenant = ""
        self._draft: _Draft | None = None
        self._unsubmitted: dict[str, bytes] = {}
        self._confirmation: _Confirmation | None = None
        self._recall_control: tuple[str, Locator] | None = None
        self._confirmation_ms = confirmation_ms
        self._discarded: Page | None = None

    async def discard_sender_page(self) -> None:
        # The pool replaces a closed page at the next lease. Never close the
        # shared context, or carry a JSHandle into a different document.
        self._discarded = self.page
        self._draft = None
        self._confirmation = None
        self._recall_control = None
        self._chat = ""
        if not self.page.is_closed():
            await self.page.close()

    async def navigate(self, url: str) -> None:
        self.ui.trust(url)
        if self.page is self._discarded:
            # Closing may itself time out. Do not reuse an unverified page.
            await self.discard_sender_page()
            raise RuntimeError("Sender page retired")
        self._discarded = None
        self._chat = ""
        self._tenant = ""
        self._draft = None
        self._recall_control = None
        await self._discard_confirmation()
        if self.page.url != url:
            await self.page.goto(url, wait_until="domcontentloaded")
        await self._check_location()
        self._tenant = feishu_origin(self.page.url)
        if feishu_origin(url) not in GENERIC_ORIGINS and feishu_origin(url) != self._tenant:
            raise DraftDenied("identity_changed")

    async def _check_location(self) -> None:
        try:
            feishu_origin(self.page.url)
        except ValueError:
            raise WebDenied() from None
        if await self.page.locator(LOGIN).is_visible():
            raise LoginRequired()
        self.ui.trust(self.page.url)
        if self._tenant and feishu_origin(self.page.url) != self._tenant:
            raise DraftDenied("identity_changed")

    def _root(self) -> Locator:
        return (
            self.page.locator(CHAT)
            .filter(has=self.page.locator(TITLE))
            .filter(visible=True)
        )

    async def open_conversation(self, target: ConversationTarget) -> None:
        if not native_id(target.conversation_id):
            raise WebDenied()
        await self.navigate(target.url)
        await select_chat(self.page, target.conversation_id)
        self._chat = target.conversation_id
        await self._bound()

    async def identity(self) -> str:
        await self._check_location()
        state = await inspect_chat(self.page)
        if state["login"]:
            raise LoginRequired()
        if not state["online"] or not state["account"]:
            raise RuntimeError("Feishu account identity unavailable")
        return state["account"]

    async def conversation(self) -> str:
        return await self._bound()

    async def _bound(self) -> str:
        await self._check_location()
        info = await inspect_chat(self.page)
        if (
            not native_id(self._chat)
            or info["chat"] != self._chat
            or info["account"] != self.profile.expected_account_id
        ):
            raise DraftDenied("identity_changed")
        if not info["scroll"]:
            raise DraftDenied("editor_not_ready")
        if not info["online"]:
            raise RuntimeError("Feishu is disconnected")
        return self._chat

    async def separate_bubbles(self) -> bool:
        await self._bound()
        editor = self._root().locator(EDITOR)
        expand = editor.locator(_EXPAND).filter(visible=True)
        if await self._root().locator(EDITOR + _POST).count() == 1 or (
            await expand.count() == 1 and await expand.is_enabled()
        ):
            return False
        # A compact editor can still upload a standalone image via its menu.
        more = editor.locator(_MORE).filter(visible=True)
        if await more.count() != 1 or not await more.is_enabled():
            raise WebDenied()
        return True

    async def _set_text(self, editor: Locator, value: str, *, clear: bool) -> None:
        if await editor.count() != 1 or not await editor.is_editable():
            raise DraftDenied("editor_not_ready")
        if clear:
            await editor.press("Control+a")
            await editor.press("Backspace")
        expected = _normalize_newlines(value)
        if expected:
            await editor.focus()
            for index, line in enumerate(expected.split("\n")):
                if index:
                    await self.page.keyboard.press("Shift+Enter")
                if line:
                    await self.page.keyboard.insert_text(line)
        actual = await editor.evaluate(
            r"""el => el.innerText.replace(/[\u200b-\u200d\u2060\ufeff]/g, "")"""
        )
        # Slate can leave trailing newlines after its zero-width placeholders are removed.
        if _normalize_newlines(actual).rstrip("\n") != expected.rstrip("\n"):
            raise DraftDenied("draft_verification_failed")

    async def _upload(self, opener: Locator, bubble: Bubble) -> None:
        await self._bound()
        async with _draft_step("opening the image file chooser"):
            if self.shared_tab is not None:
                await self.page.bring_to_front()
            async with self.page.expect_file_chooser() as event:
                await opener.filter(visible=True).click()
            chooser = await event.value
        if await chooser.element.get_attribute("type") != "file":
            raise WebDenied()
        await self._bound()
        async with _draft_step("staging image files"):
            await chooser.set_files(list(bubble.files))

    async def _wait_images(self, editor: Locator, count: int) -> None:
        async with _draft_step("waiting for image previews", _IMAGE_PREVIEW_S):
            # The upload dialog and the inline editor may remount as previews
            # render. Resolve the locator again instead of polling a stale node.
            while not await editor.evaluate(
                """(root, count) => {
                    const images = [...root.querySelectorAll("img")];
                    return images.length === count &&
                        images.every(image => image.complete && image.naturalWidth > 0);
                }""",
                count,
            ):
                await sleep(0.05)

    async def _upload_inline(
        self, draft: Locator, opener: Locator, bubble: Bubble, *, expected: str
    ) -> None:
        if expected.endswith("\n"):
            # The uploader uses the current empty line for the first image.
            await draft.press("Shift+Enter")
        await self._upload(opener, bubble)
        await self._wait_images(draft, len(bubble.files))
        if expected and await draft.evaluate(_INLINE_CAPTION) != expected:
            raise DraftDenied("draft_verification_failed", "mixed draft verification failed")

    @staticmethod
    def _fingerprint(text: str) -> bytes:
        return hashlib.sha256(_normalize_newlines(text).rstrip("\n").encode()).digest()

    async def abort_draft(self) -> None:
        """Only discard our exact unsubmitted plain text on the verified account and chat."""
        chat = self._chat
        expected = self._unsubmitted.get(chat)
        if expected is None:
            return
        await self._bound()
        await self._discard_confirmation()
        draft = self._root().locator(EDITOR).locator(DRAFT)
        if await draft.count() != 1:
            return
        if await draft.locator("img").count() or await self.page.locator(_UPLOAD_MODAL).filter(visible=True).count():
            self._unsubmitted.pop(chat, None)
            return
        text = await draft.evaluate(r"""el => el.innerText.replace(/[\u200b-\u200d\u2060\ufeff]/g, "")""")
        if text and self._fingerprint(text) == expected:
            await self._bound()
            await draft.press("Control+a", timeout=1000)
            await draft.press("Backspace", timeout=1000)
            await draft.locator(_PLACEHOLDER).wait_for(state="attached", timeout=1000)
        self._unsubmitted.pop(chat, None)
        self._draft = None

    @staticmethod
    async def _occupied(draft: Locator) -> bool:
        return bool(await draft.evaluate(
            r"""(el, placeholder) => {
                const copy = el.cloneNode(true);
                copy.querySelectorAll(placeholder).forEach(node => node.remove());
                return !!copy.querySelector("img") ||
                    !!copy.textContent.replace(/[\u200b-\u200d\u2060\ufeff\n\r]/g, "");
            }""", _PLACEHOLDER,
        ))

    async def _dismiss_upload(self, modal: Locator) -> None:
        if await modal.count() != 1:
            raise DraftDenied("upload_modal_present")
        await self.page.keyboard.press("Escape")
        try:
            await modal.wait_for(state="hidden", timeout=350)
        except PlaywrightTimeoutError:
            await self._bound()
            if not await modal.count():
                return
            cancel = modal.locator(".ud__modal__footer__btns").get_by_role(
                "button", name=re.compile(r"^(取消|Cancel)$", re.IGNORECASE)
            )
            if not await cancel.count():
                cancel = modal.locator(".ud__modal__close")
            await cancel.click(timeout=800)
            await modal.wait_for(state="hidden", timeout=800)

    async def _reset_composer(self, draft: Locator, modal: Locator) -> None:
        """Empty only the verified destination's normal composer before a new send."""
        reason = "editor_not_ready"
        try:
            async with timeout(4):
                await self._bound()
                had_upload = bool(await modal.count())
                if had_upload:
                    reason = "upload_modal_present"
                    await self._dismiss_upload(modal)
                    await self._bound()
                if await draft.count() != 1 or not await draft.is_editable():
                    raise DraftDenied("editor_not_ready")
                occupied = await self._occupied(draft)
                if occupied:
                    reason = "existing_draft"
                    await draft.focus()
                    await self._bound()
                    await draft.press("Control+a")
                    await draft.press("Backspace")
                if occupied or had_upload:
                    await draft.locator(_PLACEHOLDER).wait_for(state="attached", timeout=1000)
                if await modal.count():
                    raise DraftDenied("upload_modal_present")
                if await draft.locator(_PLACEHOLDER).count() != 1:
                    raise DraftDenied("placeholder_missing")
                if occupied or had_upload:
                    await self._bound()
                    if await self._occupied(draft):
                        raise DraftDenied("existing_draft")
                    _LOG.warning("auto_cleared_residual_draft", upload=had_upload, draft=occupied)
        except (PlaywrightError, TimeoutError):
            raise DraftDenied(reason) from None

    async def prepare(self, bubble: Bubble) -> None:
        conversation = await self._bound()
        if not (await inspect_chat(self.page))["chatable"]:
            raise DraftDenied("chat_not_writable")
        await self._discard_confirmation()
        self._draft = None
        text = _publication_text(bubble.text)
        if not text and not bubble.files:
            raise DraftDenied("draft_verification_failed", "empty message after removing leading line breaks")
        async with _draft_step("locating the active message list"):
            await (
                self._root()
                .locator(SCROLLER)
                .evaluate("el => { el.scrollTop = el.scrollHeight; }")
            )
        editor = self._root().locator(EDITOR)
        draft = editor.locator(DRAFT)
        upload_modal = self.page.locator(_UPLOAD_MODAL).filter(visible=True)
        self._unsubmitted.pop(conversation, None)
        await self._reset_composer(draft, upload_modal)
        use_post = bool(bubble.files and (text or len(bubble.files) > 1))
        standalone_upload = bool(bubble.files) and not use_post
        if use_post and not await self._root().locator(EDITOR + _POST).count():
            async with _draft_step("opening the rich text composer"):
                await editor.locator(_EXPAND).filter(visible=True).click()
                await self._root().locator(EDITOR + _POST).locator(DRAFT).wait_for()
        post_open = await self._root().locator(EDITOR + _POST).count() == 1
        if standalone_upload and post_open:
            async with _draft_step("opening the compact image composer"):
                await editor.locator(
                    'button:has(svg[data-icon="MinimizeOutlined"])'
                ).click()
                await (
                    self._root()
                    .locator(EDITOR + ".lark__editor-container--simple")
                    .locator(DRAFT)
                    .wait_for()
                )
        draft_touched = False
        try:
            if text:
                draft_touched = True
                if not bubble.files:
                    self._unsubmitted[conversation] = self._fingerprint(text)
                await self._set_text(draft, text, clear=False)
            if not bubble.files:
                button = editor.locator(SEND)
            elif use_post:
                draft_touched = True
                await self._upload_inline(
                    draft, editor.locator(_DIRECT_IMAGE), bubble, expected=text
                )
                button = editor.locator(SEND)
            else:
                async with _draft_step("opening the image tools menu"):
                    await editor.locator(_MORE).filter(visible=True).click()
                await self._upload(
                    self.page.locator(_MORE_IMAGE).filter(visible=True), bubble
                )
                async with _draft_step("opening the image confirmation dialog"):
                    await upload_modal.wait_for()
                await self._wait_images(upload_modal, 1)
                button = upload_modal.locator(".ud__modal__footer__btns").get_by_role(
                    "button", name=re.compile(r"^(发送|Send)$", re.IGNORECASE)
                )
            try:
                async with _draft_step("locating the submit control"):
                    await button.wait_for()
            except PlaywrightTimeoutError:
                if standalone_upload:
                    raise
                raise DraftDenied("send_button_disabled") from None
            if await button.count() != 1 or not await button.is_enabled():
                raise DraftDenied("send_button_disabled")
        except (Exception, CancelledError) as exc:
            if text and not bubble.files and (
                not isinstance(exc, WebDenied)
                or isinstance(exc, DraftDenied) and exc.code == "send_button_disabled"
            ):
                # Timeout or navigation can replace the editor. A locator may
                # now point at a different draft, so only clear an exact match.
                with suppress(Exception, CancelledError):
                    async with timeout(2):
                        await self.abort_draft()
                raise
            with suppress(Exception, CancelledError):
                if await upload_modal.count() == 1:
                    await upload_modal.locator(".ud__modal__close").click(timeout=1000)
                    await upload_modal.wait_for(state="hidden", timeout=1000)
            if draft_touched:
                with suppress(Exception, CancelledError):
                    current = await inspect_chat(self.page)
                    if (
                        current["chat"] == conversation
                        and current["account"] == self.profile.expected_account_id
                        and await draft.count() == 1
                    ):
                        await draft.press("Control+a", timeout=1000)
                        await draft.press("Backspace", timeout=1000)
                        await draft.locator(_PLACEHOLDER).wait_for(
                            state="attached", timeout=1000
                        )
                        self._unsubmitted.pop(conversation, None)
            elif standalone_upload:
                with suppress(PlaywrightError, CancelledError):
                    if await self.page.locator(_MORE_IMAGE).filter(visible=True).count() == 1:
                        await self.page.keyboard.press("Escape")
            raise
        image_scope = (upload_modal if standalone_upload else draft) if bubble.files else None
        self._draft = _Draft(bubble, button, text, image_scope=image_scope)

    async def ticket(self) -> str:
        await self._bound()
        if self._draft is None or self._confirmation is not None:
            raise DraftDenied("editor_not_ready")
        draft = self._draft
        if draft.image_scope is not None:
            await self._wait_images(draft.image_scope, len(draft.bubble.files))
        if not await draft.button.is_enabled():
            raise DraftDenied("send_button_disabled")
        prior = draft.prior
        token = secrets.token_hex(24)
        handle = await draft.button.evaluate_handle(
            _WATCH,
            {
                "chat": self._chat,
                "account": self.profile.expected_account_id,
                "mid": prior["id"] if prior else None,
                "version": (prior["version"] or 0) if prior else 0,
                "cid": prior["cid"] if prior else None,
                "expectedText": draft.expected_text,
                "files": len(draft.bubble.files),
            },
        )
        self._confirmation = _Confirmation(token, handle)
        return token

    async def _publish(self, *, edit: bool) -> None:
        await self._bound()
        if (
            self._draft is None
            or self._confirmation is None
            or (self._draft.prior is not None) != edit
        ):
            raise WebDenied()
        await self._draft.button.click(timeout=_DRAFT_CONTROL_S * 1000)

    async def publish(self, bubble: Bubble) -> None:
        if self._draft is None or self._draft.bubble != bubble:
            raise WebDenied()
        self._unsubmitted.pop(self._chat, None)
        await self._publish(edit=False)

    async def confirm(self, ticket: str, account: str, conversation: str) -> str:
        watch = self._confirmation
        if (
            watch is None
            or ticket != watch.token
            or account != self.profile.expected_account_id
            or conversation != self._chat
        ):
            raise WebDenied()
        try:
            handle = await self.page.wait_for_function(
                "watch => watch.read()", arg=watch.handle, timeout=self._confirmation_ms
            )
            try:
                result = cast(dict[str, object], await handle.json_value())
            finally:
                await handle.dispose()
            mid = result.get("id")
            await self._bound()
            if (
                result.get("ok") is not True
                or not isinstance(mid, str)
                or not native_id(mid)
            ):
                raise RuntimeError("Feishu confirmation ambiguous")
            return mid
        except (PlaywrightTimeoutError, RuntimeError):
            with suppress(PlaywrightError):
                details = cast(
                    dict[str, object],
                    await watch.handle.evaluate("watch => watch.diagnostics()"),
                )
                _LOG.warning("feishu_confirmation_unverified", **details)
            raise
        finally:
            self._draft = None
            await self._discard_confirmation()

    async def _discard_confirmation(self) -> None:
        current, self._confirmation = self._confirmation, None
        if current is not None:
            try:
                await current.handle.evaluate("watch => watch.close()")
            finally:
                await current.handle.dispose()

    async def _row(self, mid: str) -> tuple[Locator, RowEvidence]:
        await self._bound()
        if not native_id(mid):
            raise WebDenied()
        row = self._root().locator(SCROLLER + f' {ROWS}[data-id="{mid}"]')
        if not await row.count():
            try:
                await seek_row(self.page, self._chat, mid)
            except ValueError:
                raise WebDenied() from None
        data = cast(
            RowEvidence | None,
            await self.page.evaluate(
                _MESSAGE,
                {
                    "id": mid,
                    "chat": self._chat,
                    "account": self.profile.expected_account_id,
                },
            ),
        )
        if data is None or await row.count() != 1:
            raise WebDenied()
        return row, data

    async def _menu(self, row: Locator, action: str) -> Locator:
        menu = self.page.locator(_MENU).filter(visible=True)
        if await menu.count():
            await self.page.keyboard.press("Escape")
            await menu.first.wait_for(state="hidden")

        trigger = row.locator(TRIGGER)
        await trigger.scroll_into_view_if_needed()
        position = await trigger.evaluate(
            """el => {
                const rect = el.getBoundingClientRect();
                const points = size => {
                    const inset = Math.min(1, size / 2);
                    return [Math.min(12, size / 2), inset, size - inset, size / 2];
                };
                for (const y of points(el.clientHeight)) {
                    for (const x of points(el.clientWidth)) {
                        const target = el.ownerDocument.elementFromPoint(
                            rect.left + el.clientLeft + x, rect.top + el.clientTop + y
                        );
                        if (target && el.contains(target) && !target.matches("img")) {
                            return {x, y};
                        }
                    }
                }
                return null;
            }"""
        )
        if position is None:
            raise RuntimeError("Cannot confirm message menu hit target")
        await trigger.click(button="right", position=position)
        await menu.first.wait_for()
        suffix = "REEDIT" if action == "edit" else "RECALL"
        control = (
            self.page.get_by_role("menuitem")
            .and_(self.page.locator(f'{_MENU}[data-menu-id$="-{suffix}"]'))
            .filter(visible=True)
        )
        count = await control.count()
        if count > 1:
            raise RuntimeError("Ambiguous message action menu")
        if count == 0 or not await control.is_enabled():
            with suppress(PlaywrightError):
                await self.page.keyboard.press("Escape")
            raise WebDenied()
        return control

    async def prepare_edit(self, mid: str, bubble: Bubble) -> None:
        await self._discard_confirmation()
        self._draft = None
        text = _publication_text(bubble.text)
        if not text and not bubble.files:
            raise WebDenied("empty message after removing leading line breaks")
        row, prior = await self._row(mid)
        if prior["recall"] or prior["editing"] or not prior["cid"]:
            raise WebDenied()
        panel = row.locator(_REEDIT).filter(visible=True)
        try:
            await (await self._menu(row, "edit")).click()
            draft = panel.locator(DRAFT)
            await draft.wait_for()
            await self._set_text(draft, text, clear=True)
            if await draft.locator("img").count():
                raise WebDenied()
            if bubble.files:
                await self._upload_inline(
                    draft, panel.locator(_DIRECT_IMAGE), bubble, expected=text
                )
            save = panel.locator(".reedit__button").get_by_role(
                "button", name=re.compile(r"^(保存|Save)$", re.IGNORECASE)
            )
            if await save.count() != 1 or not await save.is_enabled():
                raise WebDenied()
        except (Exception, CancelledError):
            with suppress(PlaywrightError):
                if await panel.count() == 1:
                    cancel = panel.locator(".reedit__button").get_by_role(
                        "button", name=re.compile(r"^(取消|Cancel)$", re.IGNORECASE)
                    )
                    await cancel.click(timeout=1000)
                    await panel.wait_for(state="hidden", timeout=1000)
            raise
        self._draft = _Draft(bubble, save, text, prior, draft if bubble.files else None)

    async def save_edit(self) -> None:
        await self._publish(edit=True)

    async def is_recalled(self, mid: str) -> bool:
        _, info = await self._row(mid)
        return info["recall"]

    @asynccontextmanager
    async def _recall_step(self, seconds: float) -> AsyncIterator[None]:
        try:
            async with timeout(seconds):
                yield
        except (Exception, CancelledError):
            self._recall_control = None
            # Only dismiss a visible message menu on this sender page. Never
            # accept an unfamiliar dialog or change the contents of a draft.
            with suppress(PlaywrightError, TimeoutError):
                async with timeout(0.5):
                    if await self.page.locator(_MENU).filter(visible=True).count():
                        await self.page.keyboard.press("Escape")
            raise

    async def prepare_recall(self, mid: str) -> None:
        self._recall_control = None
        async with self._recall_step(_RECALL_MENU_S):
            row, info = await self._row(mid)
            if info["recall"] or info["editing"]:
                raise WebDenied()
            self._recall_control = mid, await self._menu(row, "recall")

    async def recall(self, mid: str) -> None:
        prepared, self._recall_control = self._recall_control, None
        async with self._recall_step(_RECALL_CLICK_S):
            _, info = await self._row(mid)
            if info["recall"]:
                await self.page.keyboard.press("Escape")
                return
            if prepared is None or prepared[0] != mid or not await prepared[1].is_visible():
                raise RuntimeError("Prepared recall menu no longer available")
            await prepared[1].click()

    async def confirm_recall(self, mid: str) -> None:
        async with self._recall_step(_RECALL_CONFIRM_S):
            await self._bound()
            handle = await self.page.wait_for_function(
                script(
                    "p",
                    """
                    const e = evidence();
                    const records = e.chat === p.chat && e.account === p.account
                        ? readRows(p.chat).filter(({info}) => info.id === p.mid &&
                            info.author === p.account && info.committed && info.recall) : [];
                    return records.length === 1;
                    """,
                ),
                arg={
                    "mid": mid,
                    "chat": self._chat,
                    "account": self.profile.expected_account_id,
                },
            )
            await handle.dispose()

    async def close(self) -> bool:
        try:
            await self._discard_confirmation()
        except Exception:
            pass
        return await super().close()
