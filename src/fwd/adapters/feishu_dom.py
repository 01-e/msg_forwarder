"""Shared, read-only DOM evidence for Feishu's web messenger adapters."""

from __future__ import annotations

import asyncio
import re
from typing import TYPE_CHECKING, TypedDict, cast
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from playwright.async_api import Locator, Page

MESSENGER = "/next/messenger/"
DEFAULT_MESSENGER = "https://www.feishu.cn" + MESSENGER
GENERIC_ORIGINS = frozenset(
    f"https://{prefix}{domain}"
    for domain in ("feishu.cn", "larksuite.com")
    for prefix in ("", "www.")
)
LOGIN = ".passport-layout-web-login .login-content-container"
TITLE = ".chatContainer__headerWrapper .chatWindow_header_title > .chatWindow_chatName"
CHAT = ".chatContainer_contentWrapper"
LIST = ".messageContainer > .messageList"
SCROLLER = LIST + " .scroller"
ROWS = ".list_items .messageItem-wrapper[data-id]"
ITEM = ".js-message-item"
TRIGGER = ".MessageContextMenuTrigger"
EDITOR = ".chatEditor .chatEditorContainer"
DRAFT = ".editor-kit-container[data-slate-editor='true'][contenteditable='true']"
SEND = ".toolbar-item-submit-button:not(.toolbar-item--disabled) button"


def native_id(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9]{19}", value) is not None


def feishu_origin(url: str) -> str:
    if "\\" in url or any(
        character.isspace() or not character.isprintable() for character in url
    ):
        raise ValueError("invalid Feishu URL")
    parts = urlsplit(url)
    host = parts.hostname or ""
    if (
        parts.scheme != "https"
        or not re.fullmatch(r"(?:[a-z0-9-]+\.)*(?:feishu\.cn|larksuite\.com)", host)
        or parts.username is not None
        or parts.port not in (443, None)
    ):
        raise ValueError("invalid Feishu origin")
    return f"https://{host}"


def messenger_url(url: str) -> str:
    origin = feishu_origin(url)
    parts = urlsplit(url)
    if parts.path != MESSENGER or parts.query or parts.fragment:
        raise ValueError("invalid Feishu messenger URL")
    return origin + MESSENGER


def landed_messenger(url: str) -> str:
    """Normalize a trusted messenger landing, dropping navigation parameters."""
    origin = feishu_origin(url)
    if urlsplit(url).path.rstrip("/") != MESSENGER.rstrip("/"):
        raise ValueError("invalid Feishu messenger URL")
    return origin + MESSENGER


class ChatEvidence(TypedDict):
    login: bool
    online: bool
    chat: str | None
    account: str | None
    scroll: bool
    chatable: bool
    first: int | None
    last: int | None
    lastId: str | None


class RowEvidence(TypedDict):
    id: str
    chat: str
    author: str | None
    created: int | None
    position: int | None
    cid: str | None
    version: int | None
    editTime: int | None
    updateTime: int | None
    local: bool
    committed: bool
    recall: bool
    editing: bool
    itemType: str


# These functions operate exclusively on the current chat DOM and its mounted
# React model. The dynamic expando suffix never forms part of a selector.
DOM_JS = r"""
const ID = value => typeof value === "string" && /^[0-9]{19}$/.test(value);
const visible = node => !!node?.getClientRects().length &&
    getComputedStyle(node).visibility !== "hidden";
const unique = nodes => nodes.length === 1 ? nodes[0] : null;
const fiberProps = (node, depth) => {
    const key = node && Object.getOwnPropertyNames(node).find(
        name => /^(?:__reactInternalInstance|__reactFiber)\$/.test(name)
    );
    let fiber = key ? node[key] : null;
    while (fiber && depth-- > 0) fiber = fiber.return;
    return fiber?.memoizedProps;
};
const field = (model, name) => model?._map?.get?.(name);
const position = value => Number.isSafeInteger(value) ? value : null;
const timestamp = value => {
    if (typeof value !== "number" && typeof value !== "string") return null;
    return /^[1-9][0-9]{12}$/.test(String(value)) ? Number(value) : null;
};
const chatRoot = () => unique([...document.querySelectorAll(".chatContainer_contentWrapper")].filter(
    node => visible(node) && visible(node.querySelector(
        ".chatContainer__headerWrapper .chatWindow_header_title > .chatWindow_chatName"
    ))
));
const messageList = () => chatRoot()?.querySelector(".messageContainer > .messageList");
const evidence = () => {
    const root = chatRoot();
    const scroller = messageList()?.querySelector(".scroller");
    const title = root?.querySelector(".chatWindow_header_title > .chatWindow_chatName");
    const editor = root?.querySelector(".chatEditor .chatEditorContainer");
    const editorProps = fiberProps(editor, 1);
    const chatModel = editorProps?.chat;
    const heading = fiberProps(title, 6)?.chatId;
    const feed = unique([...document.querySelectorAll(
        "[data-feed-id] .a11y_feed_card_item[data-feed-active='true']"
    )].filter(visible));
    const active = feed?.closest("[data-feed-id]")?.getAttribute("data-feed-id");
    const account = field(editorProps?.currentUser, "id") ?? editorProps?.currentUser?.id;
    const lastId = field(chatModel, "lastVisibleMessageId");
    return {
        login: visible(document.querySelector(".passport-layout-web-login .login-content-container")),
        online: navigator.onLine,
        chat: ID(active) && active === heading && active === field(chatModel, "id") ? active : null,
        account: ID(account) ? account : null, scroll: visible(scroller),
        chatable: field(chatModel, "chatable") === true,
        first: position(field(chatModel, "firstMessagePosition")),
        last: position(field(chatModel, "lastVisibleMessagePosition")),
        lastId: ID(lastId) ? lastId : null
    };
};
const inspectRow = (row, chat) => {
    const item = row.querySelector(".js-message-item");
    const id = row.getAttribute("data-id");
    const trigger = item?.querySelector(".MessageContextMenuTrigger");
    const editing = !!item?.querySelector(".lark__editor--reedit");
    if (!id || !item || id !== item.id || (trigger?.id && id !== trigger.id)) return null;
    const model = fiberProps(row, 2)?.message;
    if (!model || model !== fiberProps(item, 3)?.message) return null;
    const entity = field(model, "message");
    if (field(entity, "id") !== id || field(entity, "chatId") !== chat) return null;
    const author = model.getFromId?.();
    const cid = field(entity, "cid");
    const update = field(entity, "updateTime");
    const recalled = field(entity, "isRecalled") === true;
    const recall = recalled && !!item.querySelector(".system-text");
    // A URL preview can be attached to text or images after the message renders.
    const preview = item.querySelector(".message-url-preview-container");
    const hasMessageMedia = preview && media(row).length > 0;
    let itemType = "system";
    if (item.classList.contains("file-message")) itemType = "file";
    else if (item.querySelector(".reply-header")) itemType = "quote";
    else if (item.classList.contains("im-image-message")) itemType = "image";
    else if (preview && !hasMessageMedia && !text(body(row)).trim()) itemType = "card";
    else if (item.classList.contains("post-message") || hasMessageMedia) itemType = "rich";
    else if (item.classList.contains("text-message") || preview) itemType = "text";
    return {
        id, chat, author: ID(author) ? author : null, created: timestamp(model.getCreateTime?.()),
        position: position(field(entity, "position")),
        cid: typeof cid === "string" ? cid : null, version: position(field(entity, "editVersion")),
        editTime: timestamp(field(entity, "editTimeMs")),
        updateTime: /^[1-9][0-9]{9}$/.test(String(update)) ? Number(update) * 1000 : timestamp(update),
        local: model.isLocal?.() === true,
        committed: ID(id) && (recall || model.isSuccess?.() === true) && model.isLocal?.() === false &&
            model.isSending?.() === false && model.isFail?.() === false && (!recalled || recall),
        recall, editing, itemType
    };
};
const readRows = chat => {
    const view = messageList()?.querySelector(".scroller");
    if (!chat || !view) return [];
    return [...view.querySelectorAll(".list_items .messageItem-wrapper[data-id]")].flatMap(row => {
        const info = inspectRow(row, chat);
        return info ? [{row, info}] : [];
    });
};
const previewCard = ".message-url-preview-container";
const excludedContent = `.reply-header, ${previewCard}`;
const body = row => [...row.querySelectorAll(".message-content .richTextContainer")].find(
    node => !node.closest(excludedContent)
);
const media = row => [...row.querySelectorAll(
    ".message-section .chat-image__wrapper, .richTextContainer figure.rich-text-image"
)].filter(node => !node.closest(excludedContent));
const text = container => {
    if (!container) return "";
    const ignored = `figure,.message__content--reedit,${previewCard},svg,script,style`;
    const render = node => {
        if (node.nodeType === Node.TEXT_NODE) return node.nodeValue ?? "";
        if (!(node instanceof Element)) return "";
        if (node.matches(ignored)) return "";
        if (node.matches("br")) return "\n";
        if (node.matches("a.rich-text-anchor")) {
            const title = node.querySelector(".open-url-preview-inline__title-light");
            if (title || node.querySelector(".message-feature__open-url-preview-inline")) {
                return node.getAttribute("href") || title?.getAttribute("data-href") || "";
            }
        }
        return [...node.childNodes].map(render).join("");
    };
    // The plain-text renderer represents newlines as its own span. Post
    // paragraphs are distinct block nodes and need an explicit boundary.
    const docs = container.querySelector(":scope > .richTextDocs") ?? container;
    const nodes = [...docs.childNodes].filter(node => node instanceof Element
        ? !node.matches(ignored)
        : node.nodeType === Node.TEXT_NODE && /[^ \t\r\n]/.test(node.nodeValue ?? ""));
    if (!nodes.length || !nodes.every(node => node instanceof Element &&
        node.matches("div.rich-text-paragraph"))) return render(docs);
    return nodes.map(paragraph => {
        const value = render(paragraph);
        // Empty blocks use a BR or a literal newline as a layout placeholder.
        const blank = value.replace(/[\u200b-\u200d\u2060\ufeff]/g, "") === "\n";
        const literalBreak = [...paragraph.childNodes].some(node =>
            node.nodeType === Node.TEXT_NODE && node.nodeValue?.includes("\n"));
        return blank && (literalBreak || paragraph.querySelector("br")) ? "" : value;
    }).join("\n");
};
"""


def script(parameters: str, operations: str) -> str:
    return f"({parameters}) => {{\n{DOM_JS}\n{operations}\n}}"


async def inspect_chat(page: Page) -> ChatEvidence:
    return cast(ChatEvidence, await page.evaluate(script("", "return evidence();")))


FEED_CARD = "[data-feed-id] .a11y_feed_card_item"
SIDEBAR_VIEWPORT = """
selector => {
    const candidates = new Map();
    for (const card of document.querySelectorAll(selector)) {
        if (!card.getClientRects().length || getComputedStyle(card).visibility !== "visible") continue;
        for (let parent = card.parentElement; parent && parent !== document.body;
             parent = parent.parentElement) {
            if (parent === document.documentElement) break;
            const overflow = getComputedStyle(parent).overflowY;
            if (/^(auto|scroll|overlay)$/.test(overflow) &&
                    parent.clientHeight > 0 && parent.scrollHeight > parent.clientHeight) {
                candidates.set(parent, (candidates.get(parent) || 0) + 1);
                break;
            }
        }
    }
    return [...candidates].sort((left, right) => right[1] - left[1])[0]?.[0] ?? null;
}
"""
SIDEBAR_STEP = """
(el, top) => {
    if (!el.isConnected) return null;
    el.scrollTop = top + Math.max(1, Math.floor(el.clientHeight * 0.75));
    return el.scrollTop;
}
"""
SIDEBAR_MAX_ROUNDS = 160
SIDEBAR_IDLE_ROUNDS = 4


async def _mount_feed(page: Page, feed: Locator) -> None:
    """Find an off-screen card even when the virtual list unmounts old slots."""
    if await feed.count():
        return
    await page.locator(FEED_CARD).first.wait_for(state="visible")
    viewport = await page.evaluate_handle(SIDEBAR_VIEWPORT, FEED_CARD)
    try:
        if not await viewport.evaluate("el => !!el"):
            return
        await viewport.evaluate("el => { el.scrollTop = 0; }")
        cursor = idle = 0
        for _ in range(SIDEBAR_MAX_ROUNDS):
            await asyncio.sleep(0.25 if idle else 0.12)
            if await feed.count():
                return
            top = await viewport.evaluate(SIDEBAR_STEP, cursor)
            idle = idle + 1 if top == cursor else 0
            if top is None or idle >= SIDEBAR_IDLE_ROUNDS:
                return
            cursor = top
    finally:
        await viewport.dispose()


async def select_chat(page: Page, chat_id: str) -> None:
    """Activate only a uniquely resolved numeric sidebar item."""
    if not native_id(chat_id):
        raise ValueError("invalid Feishu Web chat ID")
    check = script(
        "id",
        """const info = evidence();
        return info.login || (info.online && info.scroll && info.chat === id);""",
    )
    current = await inspect_chat(page)
    if current["login"]:
        return
    if current["chat"] != chat_id:
        feed = page.locator(f'[data-feed-id="{chat_id}"] .a11y_feed_card_item')
        await _mount_feed(page, feed)
        await feed.wait_for(state="visible")
        if await feed.count() != 1:
            raise ValueError("ambiguous Feishu feed")
        await feed.click()
    await page.wait_for_function(check, arg=chat_id)


async def seek_row(page: Page, chat: str, message_id: str) -> None:
    """Search the virtualized chat via the same bounded viewport steps as history."""
    if not native_id(message_id):
        raise ValueError("invalid Feishu message ID")
    viewport = page.locator(CHAT + " " + SCROLLER).filter(visible=True)
    await viewport.evaluate("el => { el.scrollTop = el.scrollHeight; }")
    await viewport.evaluate(
        "el => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))"
    )
    row = page.locator(CHAT + " " + SCROLLER + f' {ROWS}[data-id="{message_id}"]')
    for _ in range(160):
        info = await inspect_chat(page)
        if not info["online"] or info["chat"] != chat or not info["scroll"]:
            raise ValueError("Feishu chat changed")
        count = await row.count()
        if count == 1:
            return
        if count > 1:
            break
        old = await viewport.evaluate("el => el.scrollTop")
        await viewport.evaluate(
            "el => { el.scrollTop -= Math.max(1, Math.floor(el.clientHeight * .75)); }"
        )
        if old == 0:
            break
        await viewport.evaluate(
            "el => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))"
        )
    raise ValueError("Feishu message row not confirmed")
