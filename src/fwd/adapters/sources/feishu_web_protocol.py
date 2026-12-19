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
    FEED_CARD,
    GENERIC_ORIGINS,
    LOGIN,
    MESSENGER,
    SCROLLER,
    SIDEBAR_IDLE_ROUNDS,
    SIDEBAR_MAX_ROUNDS,
    SIDEBAR_STEP,
    SIDEBAR_VIEWPORT,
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
    from playwright.async_api import JSHandle, Locator, Page


_FEED_ROWS = script("cards", """
return cards.map(card => {
    const id = card.closest('[data-feed-id]').getAttribute('data-feed-id');
    const preview = fiberProps(card.querySelector('.avatarWithBadge'), 5)?.preview;
    if (!preview) return {chat_id: id, name: "", chat_type: "unknown"};
    if (preview.id !== id || fiberProps(card, 4)?.value?.feedId !== id ||
        typeof preview.name !== 'string') return null;
    const tags = [...card.querySelectorAll('.ud__tag__content')].map(n => n.innerText.trim());
    const bot = preview.isBot || preview.isAgentBot || preview.isNexusAgentBot ||
        tags.includes("机器人") || (tags.includes("官方") && preview.name.includes("助手"));
    const kind = bot ? "bot" : preview.chatType === 1 ? "direct" :
        preview.chatType === 2 ? (preview.chatMode === 3 ? "topic" : "group") : "unknown";
    return {chat_id: id, name: preview.name, chat_type: kind};
}).filter(Boolean);
""")


class _FeedRow(TypedDict):
    chat_id: str
    name: str
    chat_type: Literal["unknown", "direct", "group", "topic", "bot"]


class VisibleChat(_FeedRow):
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
        """Read mounted feed models without opening chats or requiring an editor."""
        if not await self._land_messenger(page, navigate=True):
            raise SourceError("login_required")
        origin = feishu_origin(page.url)
        initial = await inspect_chat(page)
        if initial["login"]:
            raise SourceError("login_required")
        cards = page.locator(FEED_CARD).filter(visible=True)
        try:
            await cards.first.wait_for(timeout=2000)
        except PlaywrightTimeoutError:
            pass
        viewport = await page.evaluate_handle(SIDEBAR_VIEWPORT, FEED_CARD)
        position = cast(float | None, await viewport.evaluate("el => el?.scrollTop ?? null"))
        cursor = position
        seen: set[str] = set()
        chats: list[VisibleChat] = []
        idle = 0
        stalled = False
        stop = "round_limit"
        try:
            if position is not None:
                await viewport.evaluate("el => { el.scrollTop = 0; }")
                cursor = 0
            try:
                async with asyncio.timeout(45):
                    for _ in range(SIDEBAR_MAX_ROUNDS):
                        if cursor is not None:
                            await asyncio.sleep(0.25 if stalled else 0.12)
                        if feishu_origin(page.url) != origin:
                            raise SourceError("invalid_feishu_redirect")
                        if (await inspect_chat(page))["login"]:
                            raise SourceError("login_required")
                        new = await self._sidebar_batch(page, cards, origin, seen, chats)
                        if cursor is None:
                            stop = "no_scroll" if position is None else "viewport_detached"
                            break
                        next_top = cast(float | None, await viewport.evaluate(SIDEBAR_STEP, cursor))
                        stalled = next_top == cursor
                        cursor = next_top
                        idle = idle + 1 if stalled and not new else 0
                        if idle >= SIDEBAR_IDLE_ROUNDS:
                            stop = "no_new_chats"
                            break
            except TimeoutError:
                stop = "time_limit"
        finally:
            try:
                if feishu_origin(page.url) == origin:
                    if position is not None:
                        await viewport.evaluate("(el, top) => { el.scrollTop = top; }", position)
                        await asyncio.sleep(0.12)
                    previous = initial["chat"]
                    if previous and (await inspect_chat(page))["chat"] != previous:
                        async with asyncio.timeout(3):
                            await select_chat(page, previous)
            except (PlaywrightError, TimeoutError, ValueError):
                pass
            finally:
                await viewport.dispose()
        structlog.get_logger().info(
            "Feishu sidebar chats collected", chat_count=len(chats), stop_reason=stop,
        )
        return chats

    @staticmethod
    async def _sidebar_batch(
        page: Page, cards: Locator, origin: str, seen: set[str], chats: list[VisibleChat],
    ) -> bool:
        rows = cast(list[_FeedRow], await cards.evaluate_all(_FEED_ROWS))
        new = False
        fallback: dict[str, None] = {}
        for row in rows:
            chat_id = row["chat_id"]
            if chat_id in seen or not native_id(chat_id):
                continue
            name = " ".join(row["name"].split())
            if not name:
                fallback[chat_id] = None
                continue
            seen.add(chat_id)
            new = True
            chats.append({"chat_id": chat_id, "name": name, "chat_type": row["chat_type"],
                          "home_url": origin + MESSENGER})
        # Older layouts have no preview. Only these need header verification.
        if any(row["name"] for row in rows):
            return new
        for chat_id in fallback:
            if chat_id in seen:
                continue
            feed = page.locator(f'[data-feed-id="{chat_id}"] .a11y_feed_card_item')
            if await feed.count() != 1:
                continue
            seen.add(chat_id)
            new = True
            try:
                async with asyncio.timeout(3):
                    await select_chat(page, chat_id)
                    evidence = await inspect_chat(page)
                    if evidence["login"]:
                        raise SourceError("login_required")
                    if feishu_origin(page.url) != origin:
                        raise SourceError("invalid_feishu_redirect")
                    if evidence["chat"] != chat_id:
                        continue
                    titles = await page.locator(TITLE).filter(visible=True).all_inner_texts()
            except (PlaywrightTimeoutError, TimeoutError):
                continue
            if len(titles) == 1 and (name := " ".join(titles[0].split())):
                chats.append({"chat_id": chat_id, "name": name, "chat_type": "unknown",
                              "home_url": origin + MESSENGER})
        return new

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

    @staticmethod
    def _same_tenant_messenger(page: Page, origin: str) -> bool:
        try:
            current = feishu_origin(page.url)
        except ValueError:
            raise SourceError("invalid_feishu_redirect") from None
        if current != origin:
            raise SourceError("feishu_tenant_mismatch")
        try:
            landed_messenger(page.url)
        except ValueError:
            return False
        return True

    async def _settled(self, page: Page, origin: str) -> bool:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 1.5
        while not self._same_tenant_messenger(page, origin):
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(0.05)
        return True

    async def resume_chat(self, page: Page) -> None:
        """Allow a short SPA transition, then recover only on the verified tenant."""
        origin, account, target = self._origin, self._account, self._target
        if not origin or not target or not account or page.is_closed():
            raise SourceError("feishu_chat_not_ready")
        await page.wait_for_load_state("domcontentloaded")
        if not await self._settled(page, origin):
            if await page.locator(LOGIN).is_visible():
                raise SourceError("login_required")
            if not self._same_tenant_messenger(page, origin):
                response = await page.goto(
                    origin + MESSENGER, wait_until="domcontentloaded", timeout=8000,
                )
                if response is not None and response.status >= 400:
                    raise SourceError("feishu_navigation_failed")
                if not await self._settled(page, origin):
                    raise SourceError("invalid_feishu_redirect")
        before = await inspect_chat(page)
        if before["login"]:
            raise SourceError("login_required")
        if before["account"] and before["account"] != account:
            raise SourceError("feishu_account_identity_mismatch")
        if not self._same_tenant_messenger(page, origin):
            raise SourceError("invalid_feishu_redirect")
        await select_chat(page, target)
        current = await inspect_chat(page)
        if not self._same_tenant_messenger(page, origin):
            raise SourceError("invalid_feishu_redirect")
        if current["account"] != account:
            raise SourceError("feishu_account_identity_mismatch")
        if current["chat"] != target or not current["online"] or current["login"]:
            raise SourceError("feishu_chat_not_ready")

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
        at_top = False
        stalled = 0
        previous_range: tuple[int, int] | None = None
        await viewport.evaluate("el => { el.scrollTop = el.scrollHeight; }")
        try:
            for _ in range(160):
                await page.wait_for_timeout(60)
                positions: list[int] = []
                seen_count = len(seen)
                for row in await self._rows(page):
                    pos, stamp = row["position"], row["created"]
                    if (
                        pos is None
                        or pos > end_position
                        or pos < 1
                        or stamp is None
                    ):
                        continue
                    if (pos in seen and seen[pos]["id"] != row["id"]) or (
                        pos == end_position and bound_id and row["id"] != bound_id
                    ):
                        raise SourceError("feishu_history_changed")
                    positions.append(pos)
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
                visible_range = (min(positions), max(positions)) if positions else None
                if (visible_range is not None and len(seen) == seen_count
                        and (at_top or visible_range == previous_range)):
                    stalled += 1
                else:
                    stalled = 0
                if stalled >= 2:
                    # A sparse or offset window can still contain a verified tail.
                    done = end_position in seen
                    break
                previous_range = visible_range
                at_top = await viewport.evaluate("""el => {
                    el.scrollTop -= Math.max(1, Math.floor(el.clientHeight * .75));
                    return el.scrollTop <= 0;
                }""")
        finally:
            if await self.probe(page) == "ready":
                await viewport.evaluate("el => { el.scrollTop = el.scrollHeight; }")
        if not done:
            raise SourceError("feishu_history_coverage_unverified")
        for position in sorted(snapshots):
            yield snapshots[position]
