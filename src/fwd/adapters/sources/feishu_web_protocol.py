"""Feishu Web chat capture using the verified messenger DOM and row models."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from typing import TYPE_CHECKING, Literal, TypedDict, cast

import structlog
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from fwd.adapters.feishu_dom import (
    GENERIC_ORIGINS,
    LOGIN,
    MESSENGER,
    SCROLLER,
    TITLE,
    RowEvidence,
    feishu_origin,
    inspect_chat,
    landed_messenger,
    messenger_url,
    native_id,
    script,
    seek_row,
    select_chat,
)
from fwd.adapters.sources.feishu_web_source import (
    BrowserMedia,
    DOMImage,
    Edit,
    Event,
    LiveObservation,
    MessageSnapshot,
    PageHealth,
    Recall,
    SourceError,
    _origin,
    _page_local_asset,
)
from fwd.domain.models import MessageType

if TYPE_CHECKING:
    from playwright.async_api import JSHandle, Page


class VisibleChat(TypedDict):
    chat_id: str
    name: str
    chat_type: Literal["unknown"]
    home_url: str


class _Snapshot(RowEvidence):
    name: str
    body: str
    images: list[str]
    quote: str | None
    cardTitle: str | None
    cardSummary: str | None
    cardLink: str | None
    linkOnly: bool


class _Change(TypedDict):
    kind: Literal["new", "edit", "recall"]
    at: int | None
    snapshot: _Snapshot


class _Drain(TypedDict):
    events: list[_Change]
    gap: bool
    changed: bool


_SNAPSHOT = r"""
const snapshot = (row, info) => {
    const content = body(row);
    const preview = row.querySelector(".reply-header .referencePreviewTitle__message");
    const headline = row.querySelector(".open-url-preview-inline__title-light");
    const anchor = headline?.closest("a.rich-text-anchor");
    const summary = [...row.querySelectorAll(
        ".message-url-preview-container .open-url-preview__element__text"
    )].map(node => node.textContent.trim()).filter(value =>
        value && value !== headline?.textContent.trim()
    ).join("\n") || null;
    const link = headline?.getAttribute("data-href") ?? anchor?.getAttribute("href");
    const raw = text(content);
    const links = [...(content?.querySelectorAll("a.rich-text-anchor") ?? [])]
        .filter(node => !node.closest(".message-url-preview-container"));
    const images = media(row).map(wrapper => {
        const img = wrapper.querySelector("img");
        const url = img?.currentSrc || img?.getAttribute("src") || "";
        return url.startsWith("blob:" + location.origin + "/") ||
            url.startsWith("data:image/png;base64,") ? url : "";
    });
    return {...info, name: row.querySelector(".message-info-name")?.textContent.trim() ?? "",
        body: raw,
        images: !images.length && info.itemType === "image" ? [""] : images,
        quote: preview?.querySelector(".text-only, a.rich-text-anchor") ? text(preview) : null,
        cardTitle: headline?.textContent.trim() || null, cardSummary: summary,
        cardLink: /^https?:\/\//.test(link ?? "") ? link : null,
        linkOnly: links.length === 1 && text(links[0]) === raw};
};
"""
_OBSERVE = script(
    "expected",
    _SNAPSHOT
    + r"""
    const initial = evidence();
    if (initial.chat !== expected || !initial.scroll || !initial.online || initial.last === null) {
        throw Error("Feishu live baseline unavailable");
    }
    const account = initial.account;
    const known = new Map();
    let frontier = Math.max(0, initial.last);
    let changed = false, gap = false, overflow = false, events = [];
    const emit = (kind, row, info, at) => {
        if (events.length >= 4096) {
            overflow = true;
            observer.disconnect();
            return;
        }
        events.push({kind, at, snapshot: snapshot(row, info)});
    };
    for (const {info} of readRows(expected)) {
        if (info.committed && info.position !== null && info.position <= frontier) known.set(info.id, info);
    }
    const scan = () => {
        if (overflow) return;
        const current = evidence();
        if (current.login || !current.online || (current.chat && current.chat !== expected) ||
            (current.account && current.account !== account)) {
            changed = true;
            return;
        }
        if (current.chat !== expected || !current.scroll || current.last === null) return;
        const rows = readRows(expected).filter(({info}) => info.committed && info.position !== null)
            .sort((a, b) => a.info.position - b.info.position);
        for (const {row, info} of rows) {
            const previous = known.get(info.id);
            if (info.position > frontier) {
                if (info.position !== frontier + 1 || info.position > current.last) continue;
                frontier = info.position;
                if (!info.recall && info.itemType !== "system") emit("new", row, info, null);
            } else if (previous) {
                if (info.recall && !previous.recall) emit("recall", row, info, Date.now());
                else if (!info.recall && !previous.recall && !info.editing &&
                    info.editTime !== null && (info.version ?? 0) > (previous.version ?? 0)) {
                    emit("edit", row, info, info.editTime);
                }
            }
            if (!previous?.recall && (info.recall || (info.version ?? 0) >= (previous?.version ?? 0))) {
                known.set(info.id, info);
            }
        }
        gap = current.last > frontier;
    };
    const observer = new MutationObserver(scan);
    observer.observe(document.documentElement, {
        subtree: true, childList: true, attributes: true, characterData: true
    });
    return {
        drain() {
            scan();
            const out = {events, gap, changed: changed || overflow};
            events = [];
            return out;
        },
        close() { observer.disconnect(); }
    };
    """,
)
_READ = script(
    "expected",
    _SNAPSHOT
    + """
    const current = evidence();
    if (current.chat !== expected || !current.online) throw Error("Feishu chat changed");
    return readRows(expected).filter(({info}) => info.committed).map(
        ({row, info}) => snapshot(row, info)
    );
    """,
)
_WAIT_IMAGE = script(
    "ref",
    _SNAPSHOT
    + """
    const current = evidence();
    const records = current.chat === ref.chat ? readRows(ref.chat).filter(
        ({info}) => info.id === ref.id && info.committed && !info.recall
    ) : [];
    if (records.length !== 1) return false;
    const {row, info} = records[0];
    const data = snapshot(row, info);
    return data.images.length >= ref.count && data.images.every(Boolean) ? data : false;
    """,
)
_KINDS: dict[str, MessageType | Literal["RICH", "QUOTE", "CARD", "FILE"]] = {
    "text": MessageType.TEXT,
    "image": MessageType.IMAGE,
    "rich": "RICH",
    "quote": "QUOTE",
    "card": "CARD",
    "file": "FILE",
}


def _snapshot(info: _Snapshot) -> MessageSnapshot:
    kind = _KINDS.get(info["itemType"])
    if (
        info["created"] is None
        or not info["committed"]
        or info["recall"]
        or kind is None
    ):
        raise SourceError("unverified_feishu_snapshot")
    sender = info["author"] or ""
    return MessageSnapshot(
        source_created_ms=info["created"],
        native_msg_id=info["id"],
        sender_id=sender,
        sender_name=info["name"] or sender,
        msg_type=MessageType.LINK
        if kind == MessageType.TEXT and info["linkOnly"]
        else kind,
        raw_text=info["body"],
        images=tuple(DOMImage(url=url, mode="browser") for url in info["images"]),
        quoted_text=info["quote"],
        card_title=info["cardTitle"],
        card_summary=info["cardSummary"],
        card_link=info["cardLink"],
    )


class _Observation:
    def __init__(
        self, protocol: PlaywrightFeishuPageProtocol, page: Page, handle: JSHandle
    ):
        self._protocol = protocol
        self._page = page
        self._handle = handle
        self._gap = 0

    async def poll(self) -> tuple[Event, ...]:
        data = cast(_Drain, await self._handle.evaluate("observer => observer.drain()"))
        if data["changed"]:
            raise SourceError("feishu_observation_invalidated")
        self._gap = self._gap + 1 if data["gap"] and not data["events"] else 0
        if self._gap >= 5:
            raise SourceError("feishu_live_position_gap")
        events: list[Event] = []
        for change in data["events"]:
            row, at = change["snapshot"], change["at"]
            if change["kind"] == "recall" and at is not None:
                events.append(Recall(row["id"], at))
                continue
            if row["created"] is None:
                raise SourceError("feishu_creation_time_missing")
            snapshot = await self._protocol._complete(self._page, row)
            if change["kind"] == "edit" and at is not None:
                events.append(Edit(row["id"], at, snapshot=snapshot))
            else:
                events.append(snapshot)
        return tuple(events)

    async def close(self) -> None:
        try:
            await self._handle.evaluate("observer => observer.close()")
        finally:
            await self._handle.dispose()


def _trusted_page(url: str) -> bool:
    if url == "about:blank":
        return True
    try:
        feishu_origin(url)
    except ValueError:
        return False
    return True


class PlaywrightFeishuPageProtocol:
    """Resolve a configured numeric Web chat ID in a persistent Feishu profile."""

    def __init__(
        self, home_url: str | None = None, *, media: BrowserMedia | None = None,
        remember_tenant: Callable[[str, str], None] | None = None,
    ) -> None:
        self._media = media
        self._home_url = messenger_url(home_url) if home_url else None
        self._remember_tenant = remember_tenant
        self._target = ""
        self._account: str | None = None
        self._origin: str | None = None

    async def open_chat(self, page: Page, target_endpoint: str) -> Page:
        if not native_id(target_endpoint):
            raise SourceError("invalid_feishu_chat_id")
        context = page.context
        occupied = {tab for tab in context.pages if tab is not page}
        for attempt in range(3):
            try:
                return await self._open_chat(page, target_endpoint, navigate=attempt == 0)
            except PlaywrightError as exc:
                if attempt == 2 or not any(marker in str(exc).lower() for marker in (
                    "targetclosederror", "has been closed", "execution context was destroyed",
                    "cannot find context with specified id", "frame was detached",
                    "interrupted by another navigation",
                )):
                    raise
                available = [candidate for candidate in context.pages
                             if candidate not in occupied and not candidate.is_closed()
                             and _trusted_page(candidate.url)]
                if available:
                    page = available[-1]
                elif page.is_closed():
                    try:
                        page = await context.wait_for_event(
                            "page", predicate=lambda candidate: candidate not in occupied, timeout=1000
                        )
                    except PlaywrightTimeoutError:
                        continue
                    except PlaywrightError:
                        raise exc from None
        raise AssertionError("unreachable")

    async def _land_messenger(self, page: Page, *, navigate: bool) -> bool:
        if self._home_url:
            self._origin = feishu_origin(self._home_url)
            if navigate:
                response = await page.goto(self._home_url, wait_until="domcontentloaded")
                if response is not None and response.status >= 400:
                    raise SourceError("feishu_page_not_found" if response.status == 404 else "feishu_navigation_failed")
        else:
            try:
                self._origin = feishu_origin(landed_messenger(page.url))
            except ValueError:
                raise SourceError("feishu_web_home_url_required") from None
        if not navigate:
            if page.url == "about:blank":
                await page.wait_for_url(lambda url: url != "about:blank", wait_until="domcontentloaded")
            await page.wait_for_load_state("domcontentloaded")
        try:
            feishu_origin(page.url)
        except ValueError:
            raise SourceError("invalid_feishu_redirect") from None
        if self._home_url:
            # DOMContentLoaded frequently precedes the SPA's login panel or error page.
            shell = page.locator(f"{LOGIN}, {SCROLLER}, [data-feed-id] .a11y_feed_card_item").filter(visible=True)
            missing = page.get_by_text("This page isn't available", exact=True).filter(visible=True)
            await shell.or_(missing).first.wait_for(state="visible")
            try:
                feishu_origin(page.url)
            except ValueError:
                raise SourceError("invalid_feishu_redirect") from None
            if not await shell.count() and await missing.count():
                raise SourceError("feishu_page_not_found")
            if await page.locator(LOGIN).is_visible():
                return False
        try:
            landing = landed_messenger(page.url)
        except ValueError:
            raise SourceError("invalid_feishu_redirect") from None
        current = feishu_origin(landing)
        if current != self._origin and current not in GENERIC_ORIGINS and self._origin not in GENERIC_ORIGINS:
            structlog.get_logger().warning(
                "Feishu messenger redirected to another tenant",
            )
            raise SourceError("feishu_tenant_mismatch")
        self._origin = current
        return True

    async def list_visible_chats(self, page: Page) -> list[VisibleChat]:
        """Read verified entries from the currently rendered sidebar."""
        if not await self._land_messenger(page, navigate=True):
            raise SourceError("login_required")
        origin = feishu_origin(page.url)
        cards = page.locator("[data-feed-id] .a11y_feed_card_item").filter(visible=True)
        identifiers = await cards.evaluate_all(
            "cards => cards.map(card => card.closest('[data-feed-id]').getAttribute('data-feed-id'))"
        )
        initial = await inspect_chat(page)
        if initial["login"]:
            raise SourceError("login_required")
        chats: list[VisibleChat] = []
        for chat_id in dict.fromkeys(item for item in identifiers if native_id(item)):
            try:
                async with asyncio.timeout(3):
                    await select_chat(page, chat_id)
                    evidence = await inspect_chat(page)
                    if evidence["login"]:
                        raise SourceError("login_required")
                    if feishu_origin(page.url) != origin or evidence["chat"] != chat_id:
                        continue
                    titles = await page.locator(TITLE).filter(visible=True).all_inner_texts()
            except (PlaywrightTimeoutError, TimeoutError):
                continue
            if len(titles) == 1 and (name := " ".join(titles[0].split())):
                chats.append({"chat_id": chat_id, "name": name, "chat_type": "unknown",
                              "home_url": origin + MESSENGER})
        previous = initial["chat"]
        if previous and chats and previous != chats[-1]["chat_id"]:
            try:
                async with asyncio.timeout(3):
                    await select_chat(page, previous)
            except (PlaywrightTimeoutError, TimeoutError):
                pass
        return chats

    async def _open_chat(self, page: Page, target_endpoint: str, *, navigate: bool) -> Page:
        self._target, self._account = target_endpoint, None
        if not await self._land_messenger(page, navigate=navigate):
            return page
        await select_chat(page, target_endpoint)
        status = await inspect_chat(page)
        if status["login"]:
            return page
        if feishu_origin(page.url) != self._origin:
            raise SourceError("invalid_feishu_redirect")
        self._account = status["account"]
        if not self._account:
            raise SourceError("feishu_account_identity_unavailable")
        if (
            self._home_url and feishu_origin(self._home_url) in GENERIC_ORIGINS
            and self._origin and self._origin not in GENERIC_ORIGINS
        ):
            if (
                not status["online"] or status["chat"] != target_endpoint or not native_id(self._account)
            ):
                raise SourceError("feishu_chat_not_ready")
            home = self._origin + MESSENGER
            if self._remember_tenant is not None:
                self._remember_tenant(home, self._account)
            self._home_url = home
        if status["scroll"]:
            await (
                page.locator(SCROLLER)
                .filter(visible=True)
                .evaluate("el => { el.scrollTop = el.scrollHeight; }")
            )
        return page

    async def probe(self, page: Page) -> PageHealth:
        if page.is_closed():
            return "disconnected"
        try:
            origin = feishu_origin(page.url)
        except ValueError:
            return "disconnected"
        current = await inspect_chat(page)
        if current["login"]:
            return "qr_login"
        if not current["online"] or origin != self._origin:
            return "disconnected"
        if current["chat"] not in (None, self._target) or (
            current["account"] is not None and current["account"] != self._account
        ):
            return "disconnected"
        if current["chat"] == self._target and current["scroll"] and self._account:
            return "ready"
        return "container_missing"

    async def observe(self, page: Page) -> LiveObservation:
        if await self.probe(page) != "ready":
            raise SourceError("feishu_observation_unavailable")
        return _Observation(
            self, page, await page.evaluate_handle(_OBSERVE, self._target)
        )

    async def _rows(self, page: Page) -> list[_Snapshot]:
        if await self.probe(page) != "ready":
            raise SourceError("feishu_chat_not_ready")
        return cast(list[_Snapshot], await page.evaluate(_READ, self._target))

    async def _complete(self, page: Page, row: _Snapshot) -> MessageSnapshot:
        if row["images"] and not all(row["images"]):
            try:
                candidate = await page.wait_for_function(
                    _WAIT_IMAGE,
                    arg={"chat": row["chat"], "id": row["id"], "count": len(row["images"])},
                    timeout=2500,
                )
            except PlaywrightTimeoutError:
                pass
            else:
                try:
                    latest = cast(_Snapshot, await candidate.json_value())
                    if (
                        latest["version"] == row["version"]
                        and latest["body"] == row["body"]
                    ):
                        row["images"] = latest["images"]
                finally:
                    await candidate.dispose()
        result = _snapshot(row)
        if (
            not result.images
            or result.msg_type in ("FILE", "QUOTE", "CARD")
            or self._media is None
        ):
            return result
        if feishu_origin(page.url) != self._origin:
            raise SourceError("feishu_chat_not_ready")
        document = _origin(page.url)
        # Resolve the page-local bytes before virtual scrolling can revoke the URL.
        images = tuple(
            [
                replace(
                    image,
                    captured=await _page_local_asset(
                        self._media, page, image, document
                    ),
                )
                if image.url
                else image
                for image in result.images
            ]
        )
        return replace(result, images=images)

    async def read_snapshot(self, page: Page, reference: str) -> MessageSnapshot:
        if not native_id(reference):
            raise SourceError("invalid_feishu_message_reference")
        rows = [row for row in await self._rows(page) if row["id"] == reference]
        if len(rows) == 1:
            return await self._complete(page, rows[0])
        if rows:
            raise SourceError("ambiguous_feishu_snapshot")
        try:
            await seek_row(page, self._target, reference)
            rows = [row for row in await self._rows(page) if row["id"] == reference]
            if len(rows) != 1:
                raise SourceError("ambiguous_feishu_snapshot")
            return await self._complete(page, rows[0])
        finally:
            if await self.probe(page) == "ready":
                await (
                    page.locator(SCROLLER)
                    .filter(visible=True)
                    .evaluate("el => { el.scrollTop = el.scrollHeight; }")
                )

    async def history(
        self, page: Page, *, start_ms: int, end_ms: int
    ) -> AsyncIterator[MessageSnapshot]:
        if start_ms > end_ms or await self.probe(page) != "ready":
            raise SourceError("feishu_history_unavailable")
        viewport = page.locator(SCROLLER).filter(visible=True)
        current = await inspect_chat(page)
        end_position, bound_id = current["last"], current["lastId"]
        if end_position is None:
            raise SourceError("feishu_history_end_unavailable")
        if end_position <= 0:
            return
        first = max(1, current["first"] or 0)
        seen: dict[int, _Snapshot] = {}
        snapshots: dict[int, MessageSnapshot] = {}
        done = False
        await viewport.evaluate("el => { el.scrollTop = el.scrollHeight; }")
        try:
            for _ in range(160):
                await page.wait_for_timeout(60)
                for row in await self._rows(page):
                    pos, stamp = row["position"], row["created"]
                    if (
                        pos is None
                        or pos > end_position
                        or pos < first
                        or stamp is None
                    ):
                        continue
                    if (pos in seen and seen[pos]["id"] != row["id"]) or (
                        pos == end_position and bound_id and row["id"] != bound_id
                    ):
                        raise SourceError("feishu_history_changed")
                    seen[pos] = row
                    if (
                        start_ms <= stamp <= end_ms
                        and not row["recall"]
                        and row["itemType"] in _KINDS
                        and pos not in snapshots
                    ):
                        snapshots[pos] = await self._complete(page, row)
                if seen:
                    low = min(seen)
                    if (low == first or (seen[low]["created"] or 0) < start_ms) and (
                        len(seen) == end_position - low + 1 and end_position in seen
                    ):
                        done = True
                        break
                await viewport.evaluate(
                    "el => { el.scrollTop -= Math.max(1, Math.floor(el.clientHeight * .75)); }"
                )
        finally:
            if await self.probe(page) == "ready":
                await viewport.evaluate("el => { el.scrollTop = el.scrollHeight; }")
        if not done:
            raise SourceError("feishu_history_coverage_unverified")
        for position in sorted(snapshots):
            yield snapshots[position]
