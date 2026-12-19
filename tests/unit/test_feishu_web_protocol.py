"""Offline browser contract checks using the sanitized Feishu Web captures."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import mimetypes
from contextlib import AsyncExitStack
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
import pytest_asyncio
from PIL import Image
from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from playwright.async_api import async_playwright
from structlog.testing import capture_logs

from fwd.adapters.feishu_dom import EDITOR, LOGIN, SCROLLER, TRIGGER
from fwd.adapters.media.media_manager import MediaManager
from fwd.adapters.senders import feishu_real_ui
from fwd.adapters.senders.feishu_real_acct import (
    AccountProfile,
    Bubble,
    ConversationTarget,
    FeishuRealAccountSender,
    RootProcess,
    WebDenied,
    _decode,
    _read_files,
)
from fwd.adapters.senders.feishu_real_ui import (
    PlaywrightFeishuSession,
    PlaywrightFeishuWebUI,
)
from fwd.adapters.sources import feishu_web_source
from fwd.adapters.sources.feishu_web_protocol import PlaywrightFeishuPageProtocol
from fwd.adapters.sources.feishu_web_source import (
    Edit,
    FeishuWebSource,
    Recall,
    SourceError,
)
from fwd.application.ingestion_service import _normalize
from fwd.cli import feishu_login
from fwd.cli.main import Deployment, Routes, Settings
from fwd.domain.models import (
    ForwardTarget,
    ImageAsset,
    MessageType,
    SenderType,
    SourceChannel,
    SourceMessage,
    SourceType,
)
from fwd.ports.sender_adapter import (
    MutationOutcomeUnknown,
    SendOutcomeUnknown,
    SendRejected,
    SendRetryable,
)

pytestmark = pytest.mark.asyncio(loop_scope="module")

SAMPLES = Path(__file__).resolve().parents[2] / "docs" / "samples" / "feishu"
ORIGIN = "https://offline-test.feishu.cn"
HOME = ORIGIN + "/next/messenger/"
GROUP = "1000000000000000001"
OTHER_GROUP = "1000000000000000002"
ME = "2000000000000000001"
AUTHOR = "2000000000000000002"
CREATED = 1770000000000
KEY = b"offline-fixture-key" * 3
TARGET = ForwardTarget(
    target_id="target",
    sender_account_id="test-account",
    sender_type=SenderType.FEISHU_REAL_ACCOUNT,
)

# The fixtures supply the minimum React model surface proven in the selector
# report. All element structures used by the drivers come from the HTML cuts.
INSTALL = r"""({layout, messages, actions, group, other, me, author, created, png, english}) => {
    const parse = text => {
        const sample = document.createElement("template");
        sample.innerHTML = text;
        return sample.content;
    };
    const node = (doc, selector) => doc.querySelector(selector).cloneNode(true);
    const idFor = (position) => "30000000000000000" + String(position).padStart(2, "0");
    const props = (element, count, values) => {
        let fiber = {memoizedProps: values};
        for (let n = 0; n < count; n++) fiber = {return: fiber};
        element.__reactInternalInstance$offline = fiber;
    };
    const model = fields => ({_map: new Map(Object.entries(fields))});
    const act = parse(actions);
    if (english) {
        const labels = [
            ['.file-upload-reconfirm-modal .ud__modal__footer__btns button:first-child', "Send"],
            ['.file-upload-reconfirm-modal .ud__modal__footer__btns button:last-child', "Cancel"],
            ['[data-menu-id$="-REEDIT"] .message-menu-item-lable', "Edit"],
            ['[data-menu-id$="-RECALL"] .message-menu-item-lable', "Recall"],
            ['.reedit__button .ud__button--filled-primary', "Save"],
            ['.reedit__button .ud__button--outlined', "Cancel"],
        ];
        for (const [selector, label] of labels) act.querySelector(selector).textContent = label;
    }
    const msg = parse(messages);
    const templates = [...msg.querySelectorAll(".messageItem-wrapper")];
    const template = index => templates[index].cloneNode(true);
    const app = document.createElement("div");
    app.innerHTML = '<aside></aside><main class="chatContainer_contentWrapper">' +
        '<div class="chatContainer__headerWrapper"><div class="chatWindow_header_title">' +
        '<span class="chatWindow_chatName"></span></div></div>' +
        '<div class="messageContainer"></div><div class="chatEditor"></div></main>';
    document.body.replaceChildren(app);
    const root = app.querySelector("main"), title = root.querySelector(".chatWindow_chatName");
    const feed = app.querySelector("aside");
    const area = root.querySelector(".messageContainer");
    const editorArea = root.querySelector(".chatEditor");
    let selected = group, bound = 0, boundId = "";
    let nextMode = "correlated", serial = 0;
    let renderPublication = () => {};
    area.append(node(parse(layout), ".messageList"));
    const rows = () => area.querySelector(".list_items");
    const chat = () => model({id: selected, chatable: true, firstMessagePosition: -1,
        lastVisibleMessagePosition: bound, lastVisibleMessageId: boundId});
    const activate = (id, reset) => {
        selected = id;
        title.textContent = id === group ? "Test group" : "Other test group";
        props(title, 6, {chatId: id});
        props(editorArea.firstElementChild, 1, {chat: chat(), currentUser: {id: me}});
        for (const slot of feed.children) {
            slot.firstElementChild.setAttribute("data-feed-active", String(slot.dataset.feedId === id));
        }
        if (reset) {
            rows().replaceChildren();
            bound = 0;
            boundId = "";
            props(editorArea.firstElementChild, 1, {chat: chat(), currentUser: {id: me}});
        }
    };
    function roster(allowed) {
        const slot = document.createElement("div");
        slot.dataset.feedId = allowed;
        slot.innerHTML = '<button class="a11y_feed_card_item" data-feed-active="false">Open</button>';
        slot.firstElementChild.addEventListener("click", () => activate(allowed, true));
        feed.append(slot);
    }
    roster(group);
    roster(other);

    function attach(row, posit, options = {}) {
        const id = options.id ?? idFor(posit);
        const item = row.querySelector(".js-message-item");
        const trigger = item.querySelector(".MessageContextMenuTrigger");
        row.dataset.id = id;
        item.id = id;
        if (trigger) trigger.id = id;
        const sender = options.author ?? (item.classList.contains("message-self") ? me : author);
        const entity = model({
            id, chatId: selected, position: posit, cid: options.cid ?? "opaque-old",
            editVersion: options.version ?? null, editTimeMs: options.editTime ?? null,
            isRecalled: options.recall === true, updateTime: String(created / 1000)
        });
        const message = {
            _map: new Map([["message", entity]]),
            getFromId: () => sender,
            getCreateTime: () => options.created === undefined ? created + posit : options.created,
            isLocal: () => options.local === true,
            isSuccess: () => options.local !== true && options.unconfirmed !== true,
            isSending: () => false,
            isFail: () => false,
        };
        props(row, 2, {message});
        props(item, 3, {message});
        if (options.recall === true) item.classList.remove("message-self");
        if (options.text !== undefined) {
            item.querySelector(".richTextContainer").innerHTML = "";
            const span = document.createElement("span");
            span.className = "text-only";
            span.textContent = options.text;
            item.querySelector(".richTextContainer").append(span);
        }
        row.addEventListener("contextmenu", event => {
            event.preventDefault();
            const menu = document.createElement("div");
            menu.innerHTML = ''; // No active app menu or network.
            menu.append(node(act, '[data-menu-id$="-REEDIT"]'), node(act, '[data-menu-id$="-RECALL"]'));
            document.body.append(menu);
            const dismiss = event => { if (event.key === "Escape") menu.remove(); };
            document.addEventListener("keydown", dismiss, {once: true});
            menu.firstElementChild.onclick = () => {
                menu.remove();
                const wrapper = document.createElement("div");
                wrapper.className = "lark__editor--reedit";
                const draft = editorArea.querySelector("[contenteditable=true]").cloneNode(false);
                draft.textContent = item.querySelector(".richTextContainer").textContent;
                for (const image of item.querySelectorAll("figure.rich-text-image img")) {
                    draft.append(image.cloneNode(true));
                }
                simulateSlate(draft);
                const toolbar = node(act, ".lark__editor-container--post .lark__editor--toolbar");
                let images = [], caption = "";
                toolbar.querySelector('button:has(svg[data-icon="ImageOutlined"])').onclick =
                    () => chooser(files => { images = files; caption = insertDraftImages(draft, files); });
                wrapper.append(draft, toolbar, node(act, ".reedit__button"));
                row.append(wrapper);
                wrapper.querySelector("button.ud__button--filled-primary").onclick = () => {
                    const value = images.length ? caption : draft.textContent;
                    wrapper.remove();
                    const result = template(images.length ? 10 : 7);
                    attach(result, posit, {...options, id, text: value, version: 1,
                        editTime: String(created + 1300)});
                    for (const file of images) {
                        const figure = template(10).querySelector("figure.rich-text-image");
                        figure.querySelector("img").src = URL.createObjectURL(file);
                        result.querySelector(".richTextContainer").append(figure);
                    }
                    renderPublication(result, "edit");
                    setTimeout(() => row.replaceWith(result), 85);
                };
            };
            menu.lastElementChild.onclick = () => {
                menu.remove();
                const result = template(8);
                attach(result, posit, {...options, id, author: sender, text: undefined, recall: true});
                setTimeout(() => row.replaceWith(result), 85);
            };
        });
        return row;
    }
    function insert(index, posit, options = {}) {
        const row = attach(template(index), posit, options);
        rows().append(row);
        if (!options.local && posit >= bound) {
            bound = posit;
            boundId = row.dataset.id;
            activate(selected, false);
        }
        return row;
    }
    function chooser(onFiles) {
        const input = document.importNode(act.querySelector('input[type="file"]'), true);
        input.onchange = () => onFiles([...input.files]);
        input.click();
    }
    function insertDraftImages(draft, files) {
        // The composer uses the last empty line as the first image line.
        let caption = draft.innerText.replace(/\n$/, "");
        if (nextMode === "lose-extra-break") caption = caption.replace(/\n$/, "");
        const [textLine, imageLine, caretLine] = act.querySelectorAll(
            '.lark__editor-container--post [contenteditable="true"] > .ace-line'
        );
        const lines = caption ? caption.split("\n").map(value => {
            const line = textLine.cloneNode(true);
            line.querySelector("div > span > span").textContent = value;
            return line;
        }) : [];
        const images = files.map(file => {
            const line = imageLine.cloneNode(true);
            line.querySelector("img").src = URL.createObjectURL(file);
            return line;
        });
        draft.replaceChildren(...lines, ...images, caretLine.cloneNode(true));
        return caption;
    }
    function simulateSlate(draft, refresh = () => {}) {
        const append = value => {
            draft.textContent = draft.innerText + value;
            refresh();
        };
        draft.addEventListener("beforeinput", event => {
            if (event.inputType !== "insertText") return;
            event.preventDefault();
            // Bulk input can move interior blank lines to the end of the draft.
            const value = event.data.replace(/\r\n?/g, "\n");
            const adjacent = value.replace(/\n(?=\n)/g, "");
            append(adjacent + "\n".repeat(value.length - adjacent.length));
        });
        draft.addEventListener("keydown", event => {
            if (event.key !== "Enter") return;
            event.preventDefault();
            if (event.shiftKey) append("\n");
        });
        draft.addEventListener("input", event => {
            if (event.inputType === "deleteContentBackward" &&
                !draft.textContent && !draft.querySelector("img")) draft.replaceChildren();
            refresh();
        });
    }
    function buildEditor(post) {
        const ed = node(act, post ? ".lark__editor-container--post" : ".chatEditorContainer");
        editorArea.replaceChildren(ed);
        const draft = ed.querySelector("[contenteditable=true]");
        const placeholder = node(act, ".editor__custom--placeholder");
        draft.replaceChildren(placeholder);
        const button = ed.querySelector(".toolbar-item-submit-button button");
        const item = button.closest(".toolbar-item-submit-button");
        item.classList.add("toolbar-item--disabled");
        let loaded = [], caption = "";
        const refresh = () => {
            if (!draft.querySelector("img")) loaded = [];
            const empty = !draft.innerText && !loaded.length;
            if (empty) draft.replaceChildren(placeholder);
            item.classList.toggle("toolbar-item--disabled", empty);
        };
        // The sample placeholder CSS is omitted. Keep it out of innerText until typing.
        placeholder.style.display = "none";
        simulateSlate(draft, refresh);
        button.onclick = () => {
            submit(loaded.length ? caption : draft.innerText, loaded);
            buildEditor(false);
        };
        if (post) {
            ed.querySelector('button:has(svg[data-icon="ImageOutlined"])').onclick = () => chooser(files => {
                loaded = files;
                caption = insertDraftImages(draft, files);
                refresh();
            });
        } else {
            ed.querySelector(".open-inner-editor button").onclick = () => buildEditor(true);
            ed.querySelector(".toolbar-item-more-button button").onclick = () => {
                const pane = node(act, ".editor-more-panel");
                document.body.append(pane);
                pane.querySelector('.list-item:has(svg[data-icon="ImageOutlined"])').onclick = () => {
                    pane.remove();
                    chooser(files => {
                        const modal = node(act, ".file-upload-reconfirm-modal");
                        const image = modal.querySelector("img");
                        image.src = URL.createObjectURL(files[0]);
                        modal.querySelector(".ud__modal__footer__btns button").onclick = () => {
                            modal.remove();
                            submit("", files);
                        };
                        document.body.append(modal);
                    });
                };
            };
        }
        activate(selected, false);
    }

    function submit(value, files) {
        const mode = nextMode;
        const pos = bound + 1;
        const cid = "local" + String(++serial).padStart(5, "0");
        const shape = !files.length ? 6 : value ? 10 : 9;
        const fields = {cid, author: me, ...(value || !files.length ? {text: value} : {})};
        const fill = (row, stage) => {
            if (shape === 10) {
                const content = row.querySelector(".richTextContainer");
                const span = document.createElement("span");
                span.textContent = value;
                content.append(template(10).querySelector("figure.rich-text-image"));
                content.firstElementChild.replaceChildren(span);
            }
            renderPublication(row, stage);
        };
        if (mode === "stable-only") {
            fill(insert(shape, pos, fields), "committed");
            return;
        }
        const pending = insert(shape, pos, {...fields, id: cid, local: true});
        fill(pending, "local");
        if (mode === "two-local") {
            insert(6, pos + 1, {id: "local00099", cid: "local00099", local: true, text: "Other draft"});
        }
        setTimeout(() => {
            if (mode === "no-success") return;
            const options = {...fields, cid: mode === "wrong-cid" ? "local00000" : cid};
            if (mode === "in-place") {
                attach(pending, pos, options);
                fill(pending, "committed");
            } else {
                const row = attach(template(shape), pos, options);
                pending.replaceWith(row);
                fill(row, "committed");
            }
            bound = pos;
            boundId = idFor(pos);
            activate(selected, false);
            if (mode === "assistant") insert(6, pos + 1, {author, text: "Auto reply"});
        }, 85);
    }

    const style = document.createElement("style");
    style.textContent = ".scroller{height:230px;overflow-y:auto} [contenteditable=true]{min-height:25px;white-space:pre-wrap}";
    document.head.append(style);
    buildEditor(false);
    window.fixture = {
        insert, attach, template, rows, idFor, activate,
        mode: value => { nextMode = value; },
        renderWith: render => { renderPublication = render; },
        seed() {
            [0,1,2,3,4,5,6,9,10].forEach((index, i) => insert(index, i + 1));
            const [first, second, third] = rows().querySelectorAll(".chat-image__wrapper img, figure img");
            first.src = URL.createObjectURL(new Blob([Uint8Array.from(atob(png), c => c.charCodeAt(0))],
                {type: "image/png"}));
            second.src = "data:image/png;base64," + png;
            third.src = second.src;
        },
    };
}"""


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def offline_browser():
    async with async_playwright() as playwright:
        chromium = playwright.chromium
        options = {
            "headless": True,
            "args": [
                "--disable-background-networking",
                "--disable-component-update",
                "--no-proxy-server",
                "--host-resolver-rules=MAP * ~NOTFOUND",
            ],
        }
        if not Path(chromium.executable_path).is_file():
            options["channel"] = "chrome"
        browser = await chromium.launch(**options)
        try:
            yield browser
        finally:
            await browser.close()


@pytest_asyncio.fixture(loop_scope="module")
async def site(offline_browser, request):
    buf = io.BytesIO()
    Image.new("RGB", (2, 2), "red").save(buf, format="PNG")
    png = buf.getvalue()
    context = await offline_browser.new_context(service_workers="block")

    async def route_local(route):
        if route.request.url == HOME:
            await route.fulfill(
                content_type="text/html",
                body="<!doctype html><title>offline fixture</title>",
            )
        else:
            await route.abort()

    await context.route("**/*", route_local)
    context.set_default_timeout(5000)
    page = await context.new_page()
    await page.goto(HOME)
    await page.evaluate(INSTALL, site_arguments(png, getattr(request, "param", "zh-CN") == "en-US"))
    try:
        yield page, png
    finally:
        await context.close()


def site_arguments(png, english=False):
    return {
        "layout": (SAMPLES / "chat_layout.html").read_text(encoding="utf-8"),
        "messages": (SAMPLES / "messages_dom.html").read_text(encoding="utf-8"),
        "actions": (SAMPLES / "composer_actions.html").read_text(encoding="utf-8"),
        "group": GROUP,
        "other": OTHER_GROUP,
        "me": ME,
        "author": AUTHOR,
        "created": CREATED,
        "png": base64.b64encode(png).decode("ascii"),
        "english": english,
    }


def mid(position):
    return f"30000000000000000{position:02d}"


async def test_sender_identity_waits_for_editor_in_current_chat(site):
    page, _ = site
    await PlaywrightFeishuPageProtocol().open_chat(page, GROUP)
    await page.evaluate("""() => {
        const editor = document.querySelector(".chatEditorContainer");
        const props = editor.__reactInternalInstance$offline.return.memoizedProps;
        document.querySelector("aside").lastElementChild.remove();
        const user = props.currentUser;
        props.currentUser = null;
        setTimeout(() => { props.currentUser = user; }, 400);
        document.querySelector("aside").addEventListener("click", () => window.switched = true);
    }""")
    assert await feishu_login.messenger_account(page, HOME) == ME
    assert not await page.evaluate("window.switched")
    assert await feishu_login.messenger_account(page, "https://other.feishu.cn/next/messenger/") is None


async def test_lists_verified_visible_chats_and_restores_active_chat(site):
    page, _ = site
    await page.evaluate("fixture.seed()")
    protocol = PlaywrightFeishuPageProtocol()
    await protocol.open_chat(page, GROUP)
    assert await protocol.list_visible_chats(page) == [
        {"chat_id": GROUP, "name": "Test group", "chat_type": "unknown", "home_url": HOME},
        {"chat_id": OTHER_GROUP, "name": "Other test group", "chat_type": "unknown", "home_url": HOME},
    ]
    await page.get_by_text("Test group", exact=True).wait_for()


async def test_scans_virtual_sidebar_both_directions_without_duplicates(site):
    page, _ = site
    protocol = PlaywrightFeishuPageProtocol()
    await protocol.open_chat(page, GROUP)
    ids = [f"1000000000000000{number:03d}" for number in range(11, 39)]
    ids[7] = GROUP
    await page.evaluate(
        """ids => {
            const feed = document.querySelector("aside");
            feed.style.cssText = "height: 160px; overflow-y: auto; position: relative";
            const step = 40;
            let active = ids[7], timer, loaded = 20, expanding = false;
            const render = () => {
                const start = Math.floor(feed.scrollTop / step);
                const slots = ids.slice(start, Math.min(start + 4, loaded)).map((id, offset) => {
                    const slot = document.createElement("div");
                    slot.dataset.feedId = id;
                    slot.style.cssText = 'position:absolute;height:40px;top:' + ((start + offset) * step) + 'px';
                    slot.innerHTML = '<button class="a11y_feed_card_item">Open</button>';
                    slot.firstElementChild.addEventListener("click", () => {
                        active = id;
                        fixture.activate(id, true);
                        document.querySelector(".chatWindow_chatName").textContent = "Group " + id;
                    });
                    return slot;
                });
                const spacer = document.createElement("div");
                spacer.style.height = (loaded * step) + "px";
                spacer.append(document.createElement("span"));
                feed.replaceChildren(spacer, ...slots);
                for (const slot of slots)
                    slot.firstElementChild.dataset.feedActive = String(slot.dataset.feedId === active);
                if (feed.scrollTop + feed.clientHeight >= feed.scrollHeight && loaded < ids.length && !expanding) {
                    expanding = true;
                    setTimeout(() => { loaded = ids.length; render(); }, 550);
                }
            };
            const spacer = document.createElement("div");
            spacer.style.height = (ids.length * step) + "px";
            feed.replaceChildren(spacer);
            feed.scrollTop = 7 * step;
            render();
            feed.addEventListener("scroll", () => {
                clearTimeout(timer);
                timer = setTimeout(render, 50);
            });
        }""",
        ids,
    )
    with capture_logs() as logs:
        chats = await protocol.list_visible_chats(page)
    assert [row["chat_id"] for row in chats] == ids
    assert {row["chat_type"] for row in chats} == {"unknown"}
    assert logs[-1]["chat_count"] == len(ids) and logs[-1]["stop_reason"] == "no_new_chats"
    assert await page.locator(".chatWindow_chatName").inner_text() == "Group " + GROUP
    assert await page.locator("aside").evaluate("el => el.scrollTop") == 280


def ui():
    return PlaywrightFeishuWebUI(
        home_url=HOME,
        receipt_key=KEY,
        trusted_origins=frozenset({ORIGIN}),
        history_url=lambda _: HOME,
    )


def profile(tmp_path):
    return AccountProfile(user_data_dir=tmp_path / "browser", expected_account_id=ME)


@pytest.mark.parametrize("tail_visible", [True, False])
@pytest.mark.parametrize("scroll_top", [0, 48])
async def test_sparse_history_at_the_top_requires_a_verified_tail(site, tail_visible, scroll_top):
    page, _ = site
    await page.evaluate("""tailVisible => {
        fixture.insert(0, 5);
        fixture.insert(0, 9);
        if (!tailVisible) fixture.rows().lastElementChild.remove();
    }""", tail_visible)
    protocol = PlaywrightFeishuPageProtocol()
    await protocol.open_chat(page, GROUP)
    viewport = page.locator(SCROLLER)
    await viewport.evaluate(
        "(el, top) => Object.defineProperty(el, 'scrollTop', {get: () => top, set: () => {}})",
        scroll_top,
    )
    history = protocol.history(page, start_ms=CREATED, end_ms=CREATED + 10)
    if tail_visible:
        assert [row.native_msg_id async for row in history] == [mid(5), mid(9)]
    else:
        with pytest.raises(SourceError, match="feishu_history_coverage_unverified"):
            await anext(history)


async def test_console_refresh_closes_its_real_browser_tabs(site, tmp_path, monkeypatch):
    worker_page, _ = site
    context = worker_page.context
    session = SimpleNamespace(
        start=AsyncMock(), page=AsyncMock(return_value=worker_page),
        new_page=context.new_page, close=AsyncMock(return_value=True),
    )
    pool = feishu_web_source.FeishuBrowserPool(SimpleNamespace(create=lambda _: session))
    monkeypatch.setattr(feishu_web_source, "_default_pool", pool)
    worker = feishu_web_source.FeishuBrowserTab(tmp_path)
    await worker.start(5)
    await worker.release(5)
    try:
        async with feishu_web_source.profile_operation(tmp_path, exclusive=False, timeout=5) as page:
            assert page is not None
            await page.set_content('<button onclick="window.open(\'about:blank\')">Open</button>')
            async with page.expect_popup() as pending:
                await page.get_by_role("button").click()
            popup = await pending.value
            assert len(context.pages) == 3 and not popup.is_closed()
        assert context.pages == [worker_page]
        assert page.is_closed() and popup.is_closed()
    finally:
        await worker.close(5)


async def test_samples_selectors_switch_parse_and_browser_media(site, tmp_path):
    page, png = site
    protocol = PlaywrightFeishuPageProtocol()
    await page.evaluate("fixture.seed()")
    assert await page.locator(SCROLLER).count() == 1
    assert await page.locator(EDITOR).count() == 1
    assert await page.locator(".list_items .messageItem-wrapper").count() == 9
    await protocol.open_chat(page, GROUP)
    assert await protocol.probe(page) == "ready"
    snapshots = [await protocol.read_snapshot(page, mid(p)) for p in range(1, 10)]
    assert [entry.msg_type for entry in snapshots] == [
        MessageType.TEXT,
        MessageType.IMAGE,
        "QUOTE",
        MessageType.LINK,
        MessageType.LINK,
        "FILE",
        MessageType.TEXT,
        MessageType.IMAGE,
        "RICH",
    ]
    assert "\n" in snapshots[0].raw_text and snapshots[0].sender_id == AUTHOR
    assert snapshots[0].source_created_ms == CREATED + 1
    assert snapshots[2].quoted_text and "\n" in snapshots[2].quoted_text
    assert (
        snapshots[4].card_title and snapshots[4].card_summary and snapshots[4].card_link
    )
    assert snapshots[7].images[0].url.startswith("data:image/png;base64,")
    assert (
        snapshots[8].raw_text == "DOM sample mixed 1127"
        and len(snapshots[8].images) == 1
    )
    history = [
        entry.native_msg_id
        async for entry in protocol.history(
            page, start_ms=CREATED + 3, end_ms=CREATED + 7
        )
    ]
    assert history == [mid(p) for p in range(3, 8)]
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda req: pytest.fail("browser media unexpectedly used HTTP")
        )
    ) as http:
        source = FeishuWebSource(
            parser=protocol,
            media=MediaManager(cache_dir=tmp_path, client=http),
            recovery=SimpleNamespace(),
        )
        source._document_origin = ("https", "offline-test.feishu.cn", 443)
        for index in (1, 7):
            image = await source._asset(page, snapshots[index].images[0])
            assert image.status == "ok"
            assert Path(image.local_path).read_bytes() == png
        production = PlaywrightFeishuPageProtocol(media=source._media)
        await production.open_chat(page, GROUP)
        captured = await production.read_snapshot(page, mid(2))
        await page.evaluate("url => URL.revokeObjectURL(url)", captured.images[0].url)
        image = await source._asset(page, captured.images[0])
        assert image.status == "ok" and Path(image.local_path).read_bytes() == png
    await protocol.open_chat(page, OTHER_GROUP)
    assert await page.get_by_text("Other test group", exact=True).count() == 1
    assert await protocol.probe(page) == "ready"
    await protocol.open_chat(page, GROUP)
    assert await page.get_by_text("Test group", exact=True).count() == 1
    await page.set_content((SAMPLES / "login_qr.html").read_text(encoding="utf-8"))
    assert await page.locator(LOGIN).count() == 1
    assert await page.locator(".new-scan-qrcode-container canvas").count() == 1
    assert await protocol.probe(page) == "qr_login"


@pytest.mark.parametrize(("position", "selector"), [
    (2, ".chat-image__wrapper"), (9, "figure.rich-text-image img"),
])
async def test_captures_image_after_lazy_mount(site, tmp_path, position, selector):
    page, png = site
    await page.evaluate("fixture.seed()")
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: pytest.fail("image must stay in its browser page")),
    ) as http:
        protocol = PlaywrightFeishuPageProtocol(media=MediaManager(cache_dir=tmp_path, client=http))
        await protocol.open_chat(page, GROUP)
        row = page.locator(f'[data-id="{mid(position)}"].messageItem-wrapper')
        await row.locator(selector).evaluate(
            """node => {
                const parent = node.parentElement;
                node.remove();
                setTimeout(() => parent.append(node), 1100);
            }"""
        )
        captured = await protocol.read_snapshot(page, mid(position))
        assert len(captured.images) == 1
        asset = captured.images[0].captured
        assert asset is not None and asset.status == "ok"
        assert Path(asset.local_path).read_bytes() == png


@pytest.mark.parametrize(
    ("prefix", "with_image"),
    [("正文  BTC\n请看：", False), ("图文  BTC\n请看：", True), ("", False)],
    ids=["text-and-link", "mixed-and-link", "card-only"],
)
async def test_url_preview_preserves_message_kind_on_ingest_and_edit(
    site, prefix, with_image
):
    page, png = site
    protocol = PlaywrightFeishuPageProtocol()
    await protocol.open_chat(page, GROUP)
    asset = ImageAsset(orig_url="", local_path="fixture.png", status="ok")
    source = FeishuWebSource(
        parser=protocol,
        media=SimpleNamespace(from_browser=AsyncMock(return_value=asset)),
        recovery=SimpleNamespace(
            has_message=AsyncMock(return_value=False), checkpoint_ingested=AsyncMock()
        ),
    )
    source._document_origin = ("https", "offline-test.feishu.cn", 443)
    source._channel = SourceChannel(
        source_id="sample", source_type=SourceType.FEISHU_CHAT, target_endpoint=GROUP
    )
    source._callbacks = SimpleNamespace(on_message=AsyncMock(), on_edit=AsyncMock())
    observer = await protocol.observe(page)
    render = r"""({prefix, version, imageSrc}) => {
        const row = version ? fixture.attach(fixture.template(4), 1, {
            version, editTime: "1770000000450"
        }) : fixture.insert(4, 1);
        const preview = row.querySelector(".message-url-preview-container");
        const content = row.querySelector(".richTextContainer");
        const headline = content.querySelector(".open-url-preview-inline__title-light");
        headline.textContent = version ? "新标题" : "旧标题";
        preview.querySelector(".open-url-preview__element__text").textContent = "你可阅读";
        if (prefix) {
            const line = document.createElement("span");
            line.className = "text-only";
            line.textContent = prefix;
            content.firstElementChild.prepend(line);
            if (imageSrc) {
                row.querySelector(".js-message-item").classList.replace("text-message", "post-message");
                const figure = fixture.template(10).querySelector("figure");
                figure.querySelector("img").src = imageSrc;
                content.append(figure);
            }
        } else {
            preview.prepend(headline);
            content.remove();
        }
        if (version) fixture.rows().firstElementChild.replaceWith(row);
    }"""
    url = "https://example.invalid/REDACTED/REDACTED"
    body_kind = MessageType.MIXED if with_image else MessageType.TEXT
    image_assets = (asset,) if with_image else ()
    image_src = (
        "data:image/png;base64," + base64.b64encode(png).decode() if with_image else ""
    )
    try:
        await page.evaluate(
            render, {"prefix": prefix, "version": 0, "imageSrc": image_src}
        )
        (event,) = await observer.poll()
        await source._event(page, event)
        incoming = source._callbacks.on_message.await_args.args[0]
        stored = _normalize(incoming, CREATED + 1, Mock())
        assert stored is not None
        if prefix:
            assert (stored.msg_type, stored.raw_text) == (body_kind, prefix + url)
            assert stored.image_assets == image_assets
        else:
            assert (stored.msg_type, stored.raw_text) == (
                MessageType.CARD_DOWNGRADED,
                f"【旧标题】\n你可阅读\n原文链接：{url}",
            )

        edited_prefix = f"编辑后\n{prefix}" if prefix else ""
        await page.evaluate(
            render, {"prefix": edited_prefix, "version": 1, "imageSrc": image_src}
        )
        (event,) = await observer.poll()
        assert isinstance(event, Edit)
        await source._event(page, event)
        edited = source._callbacks.on_edit.await_args.args[0]
        if prefix:
            assert (edited.msg_type, edited.raw_text) == (
                body_kind,
                edited_prefix + url,
            )
            assert edited.image_assets == image_assets
        else:
            assert (edited.msg_type, edited.raw_text) == (
                MessageType.CARD_DOWNGRADED,
                f"【新标题】\n你可阅读\n原文链接：{url}",
            )
    finally:
        await observer.close()


async def test_observation_certifies_edits_recall_and_recycled_rows(site):
    page, _ = site
    await page.evaluate("fixture.seed()")
    protocol = PlaywrightFeishuPageProtocol()
    await protocol.open_chat(page, GROUP)
    observer = await protocol.observe(page)
    try:
        assert await observer.poll() == ()
        await page.evaluate("() => fixture.rows().children[1].remove()")
        assert await observer.poll() == ()
        await page.evaluate("() => fixture.insert(1, 2)")
        assert await observer.poll() == ()
        await page.evaluate("() => fixture.insert(6, 10, {text:'new row'})")
        (new,) = await observer.poll()
        assert new.native_msg_id == mid(10) and new.raw_text == "new row"
        await page.evaluate("""() => {
            const prior = fixture.rows().lastElementChild;
            const edited = fixture.attach(fixture.template(7), 10,
                {version:1, editTime:"1770000000450"});
            prior.replaceWith(edited);
        }""")
        (edit,) = await observer.poll()
        assert isinstance(edit, Edit) and edit.snapshot
        assert edit.snapshot.raw_text == "DOM sample self 1127 v2"
        await page.evaluate("""() => fixture.rows().lastElementChild.replaceWith(
            fixture.attach(fixture.template(8), 10, {recall:false})
        )""")
        assert await observer.poll() == ()
        await page.evaluate("""() => fixture.rows().lastElementChild.replaceWith(
            fixture.attach(fixture.template(8), 10, {recall:true, unconfirmed:true})
        )""")
        (recall,) = await observer.poll()
        assert isinstance(recall, Recall) and recall.native_msg_id == mid(10)
        assert await observer.poll() == ()
    finally:
        await observer.close()
    await page.evaluate("() => fixture.insert(6, 11, {author:null, created:null})")
    with pytest.raises(SourceError, match="unverified_feishu_snapshot"):
        await protocol.read_snapshot(page, mid(11))
    await page.evaluate("() => fixture.insert(6, 12, {author:'missing'})")
    assert (await protocol.read_snapshot(page, mid(12))).sender_id == ""


@pytest.mark.parametrize(
    "mode", ["assistant", "interrupted", "operator", "correlated", "stable-only", "wrong-cid", "in-place", "no-success", "two-local"]
)
async def test_native_send_requires_correlated_replacement(site, tmp_path, mode):
    page, _ = site
    await page.evaluate("mode => fixture.mode(mode)", mode)
    acct = profile(tmp_path)
    session = PlaywrightFeishuSession(acct, ui(), confirmation_ms=500)
    session.page = page
    session.start = AsyncMock()
    session.root_process = AsyncMock(return_value=RootProcess(1, 1))
    sender = FeishuRealAccountSender(
        accounts={TARGET.sender_account_id: acct},
        targets={
            (TARGET.target_id, TARGET.sender_account_id): ConversationTarget(
                url=HOME, conversation_id=OTHER_GROUP
            )
        },
        ui=ui(),
        media_root=tmp_path,
        factory=SimpleNamespace(create=AsyncMock(return_value=session)),
        memory_probe=SimpleNamespace(rss=AsyncMock(return_value=0)),
    )
    payload = SourceMessage(
        msg_uid="sample",
        source_id="sample",
        source_created_ms=CREATED,
        ingested_at_ms=CREATED,
        updated_at_ms=CREATED,
        raw_text="Exact test text",
        msg_type=MessageType.TEXT,
    )
    try:
        if mode in ("assistant", "interrupted", "operator"):
            first = _decode(KEY, TARGET, await sender.send(TARGET, payload))
            assert first.ids == [mid(1)]
            draft = page.locator(".chatEditor [contenteditable=true]")
            if mode == "assistant":
                assert await page.get_by_text("Auto reply", exact=True).count() == 1
            else:
                original = session.ticket

                async def interrupted():
                    await original()
                    if mode == "operator":
                        await draft.evaluate("el => el.textContent = 'Manual draft'")
                    raise TimeoutError()

                session.ticket = interrupted
                with pytest.raises(SendRetryable, match="draft"):
                    await sender.send(TARGET, replace(payload, raw_text="Unsubmitted"))
                session.ticket = original
                if mode == "operator":
                    # Aborting the failed attempt still preserves unrelated input.
                    # Only preparing the next delivery may reset the composer.
                    assert await draft.inner_text() == "Manual draft"
                else:
                    assert await draft.inner_text() == ""
            next_receipt = await sender.send(TARGET, replace(payload, raw_text="Next message"))
            assert _decode(KEY, TARGET, next_receipt).ids == [mid(3 if mode == "assistant" else 2)]
        elif mode != "correlated":
            with pytest.raises(SendOutcomeUnknown):
                await sender.send(TARGET, payload)
        else:
            receipt = await sender.send(TARGET, payload)
            decoded = _decode(KEY, TARGET, receipt)
            assert (decoded.chat, decoded.ids) == (OTHER_GROUP, [mid(1)])
            with pytest.raises(WebDenied):
                _decode(b"x" * 32, TARGET, receipt)
    finally:
        await sender.close()


@pytest.mark.parametrize(
    ("value", "rendered", "matches"),
    [
        ("真人小号测试01", "真人小号测试01", True),
        ("第一行\r\n第二行\r\n", "第一行\n第二行", True),
        ("第一行\r\n第二行", "第一行 第二行", False),
    ],
)
async def test_draft_verification_with_slate_trailing_newlines(
    site, tmp_path, value, rendered, matches
):
    page, _ = site
    await page.set_content(
        '<div id="draft" contenteditable="true" style="white-space: pre-wrap"></div>'
    )
    editor = page.locator("#draft")
    await editor.evaluate(
        r"""(el, text) => {
            el.addEventListener("beforeinput", event => {
                event.preventDefault();
                el.textContent = text + "\u200b\n\u200b\n\u200b";
            });
            el.addEventListener("keydown", event => {
                if (event.key === "Enter" && event.shiftKey) event.preventDefault();
            });
        }""",
        rendered,
    )
    session = PlaywrightFeishuSession(profile(tmp_path), ui())
    session.page = page
    if matches:
        await session._set_text(editor, value, clear=False)
    else:
        with pytest.raises(WebDenied, match="draft verification failed"):
            await session._set_text(editor, value, clear=False)
    assert await editor.inner_text() == rendered + "\u200b\n\u200b\n\u200b"


@pytest.mark.parametrize("edit", [False, True], ids=["send", "edit"])
async def test_slate_blank_lines_survive_prepare_and_confirmation(site, tmp_path, edit):
    page, _ = site
    session = PlaywrightFeishuSession(profile(tmp_path), ui(), confirmation_ms=900)
    session.page = page
    await session.open_conversation(ConversationTarget(url=HOME, conversation_id=GROUP))
    url = "https://example.invalid/document"
    expected = f"测试，文字+链接混合发送\n\n{url}"
    if edit:
        await page.evaluate("() => fixture.insert(6, 1)")
        bubble = Bubble(f"测试，文字+链接混合发送\r\n\r{url}\r\n", ())
        expected += "\n"
        await session.prepare_edit(mid(1), bubble)
        draft = page.locator(".lark__editor--reedit [contenteditable=true]")
    else:
        bubble = Bubble(expected, ())
        await session.prepare(bubble)
        draft = page.locator(".chatEditor [contenteditable=true]")
    assert await draft.inner_text() == expected
    ticket = await session.ticket()
    if edit:
        await session.save_edit()
    else:
        await session.publish(bubble)
    assert await session.confirm(ticket, ME, GROUP) == mid(1)
    row = page.locator(f'.messageItem-wrapper[data-id="{mid(1)}"] .richTextContainer')
    assert await row.text_content() == expected


@pytest.mark.parametrize("fault", ["text", "post-upload"])
async def test_prepare_clears_failed_draft_before_next_send(site, tmp_path, fault):
    page, png = site
    session = PlaywrightFeishuSession(profile(tmp_path), ui(), confirmation_ms=900)
    session.page = page
    await session.open_conversation(ConversationTarget(url=HOME, conversation_id=GROUP))
    draft = page.locator(".chatEditor [contenteditable=true]")
    button = page.locator(".chatEditor .toolbar-item-submit-button button")
    if fault == "text":
        await draft.evaluate(
            """el => el.addEventListener('beforeinput', event => {
                event.preventDefault();
                event.stopImmediatePropagation();
                el.textContent = 'partial draft';
            }, {capture: true, once: true})"""
        )
        with pytest.raises(WebDenied, match="draft verification failed"):
            await session.prepare(Bubble("original text", ()))
    else:
        await page.evaluate(
            """() => {
                const observer = new MutationObserver(() => {
                    if (!document.querySelector('.chatEditor [contenteditable=true] img')) return;
                    observer.disconnect();
                    document.querySelector('.chatEditor .toolbar-item-submit-button button').disabled = true;
                });
                observer.observe(document.querySelector('.chatEditor'), {subtree: true, childList: true});
            }"""
        )
        files = ({"name": "sample.png", "mimeType": "image/png", "buffer": png},)
        with pytest.raises(WebDenied):
            await session.prepare(Bubble("image caption", files))
        assert await button.is_disabled()
        await button.evaluate("el => { el.disabled = false; }")
    assert await draft.inner_text() == ""
    assert await draft.locator("img").count() == 0
    assert await draft.locator(".editor__custom--placeholder").count() == 1
    assert await page.locator(".messageItem-wrapper").count() == 0

    bubble = Bubble("Next message", ())
    await session.prepare(bubble)
    ticket = await session.ticket()
    await session.publish(bubble)
    assert await session.confirm(ticket, ME, GROUP) == mid(1)


@pytest.mark.parametrize("kind", ["plain", "document-preview", "mixed-link"])
async def test_rendered_blank_lines_confirm_publication_and_edit(site, tmp_path, kind):
    page, png = site
    session = PlaywrightFeishuSession(profile(tmp_path), ui(), confirmation_ms=1200)
    session.page = page
    await session.open_conversation(ConversationTarget(url=HOME, conversation_id=GROUP))
    await page.evaluate(
        r"""kind => fixture.renderWith((row, stage) => {
            const content = row.querySelector('.richTextContainer');
            if (kind === 'plain') {
                const padding = document.createElement('span');
                padding.className = 'text-only';
                padding.textContent = '\u200b\n\u200b\n\u200b';
                content.append(padding);
                return;
            }
            if (kind === 'document-preview' && stage === 'local') return;
            const [first, soft, , , url] = content.textContent.split('\n');
            const paragraph = children => {
                const p = document.createElement('div');
                p.className = 'rich-text-paragraph';
                p.append(...children);
                return p;
            };
            const br = () => document.createElement('br');
            const docs = content.querySelector('.richTextDocs') ?? content;
            const image = content.querySelector('figure.rich-text-image');
            const sample = fixture.template(kind === 'document-preview' ? 4 : 3);
            const anchor = sample.querySelector('a.rich-text-anchor');
            anchor.setAttribute('href', url);
            if (kind === 'document-preview') {
                const title = anchor.querySelector('.open-url-preview-inline__title-light');
                // The known inline preview wrapper also works while its title is restyled.
                title.className = '';
                title.removeAttribute('data-href');
                title.textContent = 'Document title';
                const preview = sample.querySelector('.message-url-preview-container');
                const previewBody = content.cloneNode(false);
                previewBody.append('Preview summary', fixture.template(10).querySelector('figure'));
                preview.append(previewBody);
                content.closest('.message-content').prepend(preview);
                if (stage === 'edit') {
                    anchor.removeAttribute('href');
                    setTimeout(() => anchor.setAttribute('href', url), 240);
                }
            } else {
                anchor.textContent = url;
            }
            docs.replaceChildren(paragraph([first, br(), soft]), '\n  ',
                paragraph([br()]), paragraph(['\u200b', br()]), paragraph([anchor]));
            if (image) docs.append(image);
        })""",
        kind,
    )
    last_line = {
        "plain": "Last line",
        "document-preview": "https://example.larkoffice.com/docx/fixture",
        "mixed-link": "https://example.invalid/ordinary-link",
    }[kind]
    value = f"First line\nSecond line\n\n\n{last_line}"
    files = ({"name": "sample.png", "mimeType": "image/png", "buffer": png},)
    bubble = Bubble(value, files if kind == "mixed-link" else ())
    await session.prepare(bubble)
    ticket = await session.ticket()
    await session.publish(bubble)
    native = await session.confirm(ticket, ME, GROUP)
    assert native == mid(1)

    await session.prepare_edit(native, Bubble(f"Edited {value}", ()))
    ticket = await session.ticket()
    await session.save_edit()
    assert await session.confirm(ticket, ME, GROUP) == native


# Redacted DOM captures from the target's plain message and the source's edited message.
CAPTURED_PLAIN_BODY = """<div dir="REDACTED" class="richTextContainer text-align-left" data-partial-quote-enabled="true"><span class="text-only" data-eleid="3">Fixture message</span><span class="text-only" data-eleid="2">
</span><span class="text-only" data-eleid="4">
</span><span class="text-only" data-eleid="5">
</span><div data-eleid="REDACTED" style="display: inline;"><a contenteditable="false" rel="REDACTED" target="REDACTED" class="link rich-text-anchor __anchor-intercept-flag__ text-content-link" data-eleid="REDACTED" data-lark-is-custom="false" href="https://example.larkoffice.com/docx/REDACTED" data-lark-link="true"><span class="message-feature__open-url-preview-inline"><svg class="base-component__dye-image open-url-preview-inline__icon-dye-image open-url-preview-inline__icon-light" viewBox="REDACTED" width="14" height="14"><filter id="REDACTED"><feColorMatrix in="REDACTED" color-interpolation-filters="REDACTED" type="REDACTED" values="REDACTED"></feColorMatrix></filter><image x="0" y="0" width="14" height="14" filter="REDACTED" xlink:href="REDACTED"></image></svg><span class="open-url-preview-inline__title-light __anchor-intercept-flag__ __anchor-intercept-url-preview-flag__" data-href="https://example.larkoffice.com/docx/REDACTED" data-target="REDACTED">REDACTED REDACTED</span></span></a></div></div>"""
CAPTURED_EDITED_BODY = """<div dir="REDACTED" class="richTextContainer text-align-left" data-partial-quote-enabled="true"><div class="rich-text-paragraph" data-eleid="2" style="min-height: 15px;"><span class="text-only" data-eleid="3">Fixture message-已编辑</span></div><div class="rich-text-paragraph" data-eleid="4" style="min-height: 15px;">
</div><div class="rich-text-paragraph" data-eleid="5" style="min-height: 15px;">
</div><div class="rich-text-paragraph" data-eleid="6" style="min-height: 15px;"><div data-eleid="REDACTED" style="display: inline;"><a contenteditable="false" rel="REDACTED" target="REDACTED" class="link rich-text-anchor __anchor-intercept-flag__ text-content-link" data-eleid="REDACTED" data-lark-is-custom="false" href="https://example.larkoffice.com/docx/REDACTED" data-lark-link="true"><span class="message-feature__open-url-preview-inline"><svg class="base-component__dye-image open-url-preview-inline__icon-dye-image open-url-preview-inline__icon-light" viewBox="REDACTED" width="14" height="14"><filter id="REDACTED"><feColorMatrix in="REDACTED" color-interpolation-filters="REDACTED" type="REDACTED" values="REDACTED"></feColorMatrix></filter><image x="0" y="0" width="14" height="14" filter="REDACTED" xlink:href="REDACTED"></image></svg><span class="open-url-preview-inline__title-light __anchor-intercept-flag__ __anchor-intercept-url-preview-flag__" data-href="https://example.larkoffice.com/docx/REDACTED" data-target="REDACTED">REDACTED REDACTED</span></span></a></div><span class="message__content--reedit" data-disable-copy="true">REDACTED</span></div></div>"""


async def test_captured_feishu_document_preserves_three_line_feeds(site, tmp_path):
    page, _ = site
    session = PlaywrightFeishuSession(profile(tmp_path), ui(), confirmation_ms=1200)
    session.page = page
    await session.open_conversation(ConversationTarget(url=HOME, conversation_id=GROUP))
    await page.evaluate(
        """({plain, edited}) => {
            const source = fixture.insert(7, 1, {version: 1, editTime: '1770000001300'});
            source.querySelector('.richTextContainer').outerHTML = edited;
            fixture.renderWith((row, stage) => {
                const body = row.querySelector('.richTextContainer');
                if (stage === 'local') body.replaceChildren();
                else body.outerHTML = stage === 'edit' ? edited : plain;
                if (stage !== 'local') row.querySelector('.message-content').after(
                    fixture.template(4).querySelector('.message-url-preview-container'));
            });
        }""",
        {"plain": CAPTURED_PLAIN_BODY, "edited": CAPTURED_EDITED_BODY},
    )
    url = "https://example.larkoffice.com/docx/REDACTED"
    protocol = PlaywrightFeishuPageProtocol()
    await protocol.open_chat(page, GROUP)
    snapshot = await protocol.read_snapshot(page, mid(1))
    assert snapshot.raw_text == f"Fixture message-\u5df2\u7f16\u8f91\n\n\n{url}"

    outgoing = Bubble(snapshot.raw_text.replace("-\u5df2\u7f16\u8f91", "", 1), ())
    await session.prepare(outgoing)
    ticket = await session.ticket()
    await session.publish(outgoing)
    native = await session.confirm(ticket, ME, GROUP)
    assert native == mid(2)

    await session.prepare_edit(native, Bubble(snapshot.raw_text, ()))
    ticket = await session.ticket()
    await session.save_edit()
    assert await session.confirm(ticket, ME, GROUP) == native


async def test_confirmation_reports_missing_local_without_logging_message(site, tmp_path):
    page, _ = site
    session = PlaywrightFeishuSession(profile(tmp_path), ui(), confirmation_ms=650)
    session.page = page
    await session.open_conversation(ConversationTarget(url=HOME, conversation_id=GROUP))
    await page.evaluate("() => fixture.mode('stable-only')")
    outgoing = Bubble("Confidential fixture\n\n\nhttps://example.invalid/secret-path", ())
    await session.prepare(outgoing)
    ticket = await session.ticket()
    await session.publish(outgoing)
    with capture_logs() as logs, pytest.raises(PlaywrightTimeoutError):
        await session.confirm(ticket, ME, GROUP)

    (event,) = logs
    assert event["event"] == "feishu_confirmation_unverified"
    assert event["temporary_count"] == 0 and event["invalid"] is False
    assert event["committed_candidate_count"] == 1
    assert event["correlated_candidate_count"] == 0
    assert event["expected"] == {
        "text_length": len(outgoing.text), "line_feeds": 3, "media_count": 0
    }
    assert event["last_committed"] == {
        **event["expected"], "text_matches": True, "media_matches": True
    }
    assert "Confidential fixture" not in repr(event)
    assert "secret-path" not in repr(event)


# Redacted task 31 message bodies from Feishu, including literal blank paragraphs.
CAPTURED_MIXED_TARGET = """<div dir="REDACTED" class="richTextContainer text-align-left" data-partial-quote-enabled="true"><div class="richTextDocs" data-eleid="1"><div class="rich-text-paragraph" data-eleid="2" style="min-height: 15px;"><span class="text-only" data-eleid="3">Fixture message</span></div><div class="rich-text-paragraph" data-eleid="4" style="min-height: 15px;">
</div><div class="rich-text-paragraph" data-eleid="5" style="min-height: 15px;">
</div><figure class="rich-text-image" data-eleid="6"><div class="rich-text-message-img" style="line-height: 0;"><div class="base-image message-image messenger-image im-chat-bg" style="min-height: 40px; min-width: 40px; max-height: 320px; max-width: 373px; cursor: zoom-in;"><img class="messenger-image__img--white-bg base-image__content" src="REDACTED" data-image-key="REDACTED" data-origin-file="" draggable="true" data-lark-image-uri="REDACTED" data-lark-image-width="318" data-lark-image-height="311" data-resource-drag="REDACTED" style="width: 318px; height: 311px;"></div></div></figure></div></div>"""
CAPTURED_MIXED_SOURCE = """<div dir="REDACTED" class="richTextContainer text-align-left" data-partial-quote-enabled="true"><div class="richTextDocs" data-eleid="1"><div class="rich-text-paragraph" data-eleid="2" style="min-height: 15px;"><span class="text-only" data-eleid="3">Fixture message123</span></div><div class="rich-text-paragraph" data-eleid="4" style="min-height: 15px;">
</div><div class="rich-text-paragraph" data-eleid="5" style="min-height: 15px;">
</div><div class="rich-text-paragraph" data-eleid="6" style="min-height: 15px;">
</div><figure class="rich-text-image" data-eleid="7"><div class="rich-text-message-img" style="line-height: 0;"><div class="base-image message-image messenger-image im-chat-bg" style="min-height: 40px; min-width: 40px; max-height: 320px; max-width: 373px; cursor: zoom-in;"><img class="messenger-image__img--white-bg base-image__content" src="REDACTED" data-image-key="REDACTED" data-origin-file="" draggable="true" data-lark-image-uri="REDACTED" data-lark-image-width="318" data-lark-image-height="311" style="width: 318px; height: 311px;"></div></div></figure></div><div class="rich-text-paragraph" style="min-height: 15px;"><span class="message__content--reedit" data-disable-copy="true">REDACTED</span></div></div>"""


async def test_captured_mixed_message_preserves_blank_lines_and_edit_receipt(site, tmp_path):
    page, png = site
    session = PlaywrightFeishuSession(profile(tmp_path), ui(), confirmation_ms=1200)
    session.page = page
    await session.open_conversation(ConversationTarget(url=HOME, conversation_id=GROUP))
    await page.evaluate(
        r"""({source, target, imageSrc}) => {
            const row = fixture.insert(10, 1);
            row.querySelector('.richTextContainer').outerHTML = source;
            row.querySelector('img').src = imageSrc;
            fixture.renderWith(row => {
                const body = row.querySelector('.richTextContainer');
                const caption = body.textContent;
                const breaks = (caption.match(/\n+$/)?.[0] ?? '').length;
                if (breaks !== 2 && breaks !== 3) return;
                body.outerHTML = breaks === 3 ? source : target;
                row.querySelector('.text-only').textContent = caption.slice(0, -breaks);
                row.querySelector('img').src = imageSrc;
            });
        }""",
        {
            "source": CAPTURED_MIXED_SOURCE,
            "target": CAPTURED_MIXED_TARGET,
            "imageSrc": "data:image/png;base64," + base64.b64encode(png).decode("ascii"),
        },
    )
    protocol = PlaywrightFeishuPageProtocol()
    await protocol.open_chat(page, GROUP)
    snapshot = await protocol.read_snapshot(page, mid(1))
    assert snapshot.raw_text == "Fixture message123\n\n\n"
    assert len(snapshot.images) == 1
    files = ({"name": "sample.png", "mimeType": "image/png", "buffer": png},)
    outgoing = Bubble(snapshot.raw_text.replace("123", "", 1), files)
    await session.prepare(outgoing)
    ticket = await session.ticket()
    await session.publish(outgoing)
    native = await session.confirm(ticket, ME, GROUP)
    assert native == mid(2)
    assert (await protocol.read_snapshot(page, native)).raw_text == outgoing.text

    await session.prepare_edit(native, Bubble(snapshot.raw_text, files))
    ticket = await session.ticket()
    await session.save_edit()
    assert await session.confirm(ticket, ME, GROUP) == native
    edited = await protocol.read_snapshot(page, native)
    assert edited.raw_text == snapshot.raw_text
    assert len(edited.images) == 1


@pytest.mark.parametrize("edit", [False, True], ids=["send", "edit"])
async def test_mixed_draft_rejects_consumed_blank_lines_before_publication(site, tmp_path, edit):
    page, png = site
    session = PlaywrightFeishuSession(profile(tmp_path), ui())
    session.page = page
    await session.open_conversation(ConversationTarget(url=HOME, conversation_id=GROUP))
    await page.evaluate("() => fixture.mode('lose-extra-break')")
    bubble = Bubble(
        "Caption\n\n\n", ({"name": "sample.png", "mimeType": "image/png", "buffer": png},),
    )
    if edit:
        await page.evaluate("() => fixture.insert(6, 1)")
    with pytest.raises(WebDenied, match="mixed draft verification failed"):
        if edit:
            await session.prepare_edit(mid(1), bubble)
        else:
            await session.prepare(bubble)


# Redacted task 37 DOM, with the image first at the source and last at the target.
CAPTURED_LEADING_SOURCE = """<div dir="REDACTED" class="richTextContainer text-align-left" data-partial-quote-enabled="true"><div class="richTextDocs" data-eleid="1"><figure class="rich-text-image" data-eleid="2"><div class="rich-text-message-img" style="line-height: 0;"><div class="base-image message-image messenger-image im-chat-bg" style="min-height: 40px; min-width: 40px; max-height: 320px; max-width: 373px; cursor: zoom-in;"><img class="messenger-image__img--white-bg base-image__content" src="REDACTED" data-image-key="REDACTED" data-origin-file="" draggable="true" data-lark-image-uri="REDACTED" data-lark-image-width="271" data-lark-image-height="413" data-resource-drag="REDACTED" style="width: 209.976px; height: 320px;"></div></div></figure><div class="rich-text-paragraph" data-eleid="4" style="min-height: 15px;">
</div><div class="rich-text-paragraph" data-eleid="5" style="min-height: 15px;">
</div><div class="rich-text-paragraph" data-eleid="6" style="min-height: 15px;">
</div><div class="rich-text-paragraph" data-eleid="7" style="min-height: 15px;"><span class="text-only" data-eleid="8">Fixture message</span></div><div class="rich-text-paragraph" data-eleid="9" style="min-height: 15px;">
</div><div class="rich-text-paragraph" data-eleid="10" style="min-height: 15px;">
</div><div class="rich-text-paragraph" data-eleid="11" style="min-height: 15px;">
</div><div class="rich-text-paragraph" data-eleid="12" style="min-height: 15px;"><span class="text-only" data-eleid="13">Fixture end</span></div></div></div>"""
CAPTURED_LEADING_TARGET = """<div dir="REDACTED" class="richTextContainer text-align-left" data-partial-quote-enabled="true"><div class="richTextDocs" data-eleid="1"><div class="rich-text-paragraph" data-eleid="5" style="min-height: 15px;"><span class="text-only" data-eleid="6">Fixture message</span></div><div class="rich-text-paragraph" data-eleid="7" style="min-height: 15px;">
</div><div class="rich-text-paragraph" data-eleid="8" style="min-height: 15px;">
</div><div class="rich-text-paragraph" data-eleid="9" style="min-height: 15px;">
</div><div class="rich-text-paragraph" data-eleid="10" style="min-height: 15px;"><span class="text-only" data-eleid="11">Fixture end</span></div><figure class="rich-text-image" data-eleid="12"><div class="rich-text-message-img" style="line-height: 0;"><div class="base-image message-image messenger-image im-chat-bg" style="min-height: 40px; min-width: 40px; max-height: 320px; max-width: 373px; cursor: zoom-in;"><img class="messenger-image__img--white-bg base-image__content" src="REDACTED" data-image-key="REDACTED" data-origin-file="" draggable="true" data-lark-image-uri="REDACTED" data-lark-image-width="271" data-lark-image-height="413" style="width: 209.976px; height: 320px;"></div></div></figure></div></div>"""


@pytest.mark.parametrize("mixed", [False, True], ids=["text", "image-first-source"])
async def test_leading_blank_lines_use_the_same_text_for_draft_and_receipt(site, tmp_path, mixed):
    page, png = site
    session = PlaywrightFeishuSession(profile(tmp_path), ui(), confirmation_ms=1200)
    session.page = page
    await session.open_conversation(ConversationTarget(url=HOME, conversation_id=GROUP))
    await page.evaluate(
        r"""({source, target, imageSrc, mixed}) => {
            if (mixed) {
                const row = fixture.insert(10, 1);
                row.querySelector('.richTextContainer').outerHTML = source;
                row.querySelector('img').src = imageSrc;
            }
            fixture.renderWith((row, stage) => {
                const body = row.querySelector('.richTextContainer');
                const incoming = body.textContent;
                if (stage !== 'local') window.beforeLeadingTrim = incoming;
                const caption = incoming.replace(/^\n+/, '');
                if (!mixed) {
                    body.querySelector('.text-only').textContent = caption;
                    return;
                }
                const parts = caption.split('\n\n\n\n');
                body.outerHTML = target;
                const [first, last] = row.querySelectorAll('.text-only');
                first.textContent = parts[0];
                last.textContent = parts[1] ?? '';
                row.querySelector('img').src = imageSrc;
            });
        }""",
        {
            "source": CAPTURED_LEADING_SOURCE,
            "target": CAPTURED_LEADING_TARGET,
            "imageSrc": "data:image/png;base64," + base64.b64encode(png).decode("ascii"),
            "mixed": mixed,
        },
    )
    protocol = PlaywrightFeishuPageProtocol()
    await protocol.open_chat(page, GROUP)
    expected = "Fixture message\n\n\n\nFixture end"
    if mixed:
        snapshot = await protocol.read_snapshot(page, mid(1))
        assert snapshot.raw_text == "\n\n\n" + expected
        assert len(snapshot.images) == 1
        files = ({"name": "sample.png", "mimeType": "image/png", "buffer": png},)
        outgoing = Bubble(snapshot.raw_text, files)
    else:
        outgoing = Bubble("\r\n\r\n" + expected, ())
    await session.prepare(outgoing)
    ticket = await session.ticket()
    await session.publish(outgoing)
    native = await session.confirm(ticket, ME, GROUP)
    assert native == mid(2 if mixed else 1)
    assert await page.evaluate("window.beforeLeadingTrim") == expected
    published = await protocol.read_snapshot(page, native)
    assert published.raw_text == expected
    assert len(published.images) == int(mixed)

    edited_text = expected + " (edited)"
    await session.prepare_edit(native, Bubble("\r\n\n" + edited_text, outgoing.files))
    ticket = await session.ticket()
    await session.save_edit()
    assert await session.confirm(ticket, ME, GROUP) == native
    assert await page.evaluate("window.beforeLeadingTrim") == edited_text
    edited = await protocol.read_snapshot(page, native)
    assert edited.raw_text == edited_text
    assert len(edited.images) == int(mixed)


async def test_blank_caption_with_photo_uses_standalone_upload(site, tmp_path):
    page, png = site
    session = PlaywrightFeishuSession(profile(tmp_path), ui(), confirmation_ms=900)
    session.page = page
    await session.open_conversation(ConversationTarget(url=HOME, conversation_id=GROUP))
    bubble = Bubble("\r\n\n", ({"name": "sample.png", "mimeType": "image/png", "buffer": png},))
    await session.prepare(bubble)
    assert await page.locator(".file-upload-reconfirm-modal").count() == 1
    ticket = await session.ticket()
    await session.publish(bubble)
    assert await session.confirm(ticket, ME, GROUP) == mid(1)


@pytest.mark.parametrize("extra", ["interior", "trailing"])
async def test_confirmation_requires_exact_unmarked_line_breaks(site, tmp_path, extra):
    page, _ = site
    session = PlaywrightFeishuSession(profile(tmp_path), ui(), confirmation_ms=500)
    session.page = page
    await session.open_conversation(ConversationTarget(url=HOME, conversation_id=GROUP))
    await page.evaluate(
        r"""extra => fixture.renderWith((row, stage) => {
            if (stage !== 'committed') return;
            const span = row.querySelector('.richTextContainer .text-only');
            span.textContent = extra === 'interior'
                ? span.textContent.replace('\n', '\n\n') : span.textContent + '\n';
        })""",
        extra,
    )
    bubble = Bubble("First line\n\n\nLast line", ())
    await session.prepare(bubble)
    ticket = await session.ticket()
    await session.publish(bubble)
    with pytest.raises(PlaywrightTimeoutError):
        await session.confirm(ticket, ME, GROUP)
    assert await page.locator(f'.messageItem-wrapper[data-id="{mid(1)}"]').count() == 1


@pytest.mark.parametrize("sample", [9, 10], ids=["image", "mixed"])
async def test_message_menu_avoids_image_hit_targets(site, tmp_path, sample):
    page, _ = site
    session = PlaywrightFeishuSession(profile(tmp_path), ui())
    session.page = page
    await session.open_conversation(ConversationTarget(url=HOME, conversation_id=GROUP))
    await page.evaluate(
        """index => {
            const row = fixture.insert(index, 1);
            const trigger = row.querySelector(".MessageContextMenuTrigger");
            trigger.style.cssText = "position:relative;width:120px;height:120px;padding:0;border:0";
            trigger.querySelector("img").style.cssText =
                "position:absolute;left:0;top:0;width:115px;height:115px;z-index:10";
            const spacer = document.createElement("div");
            spacer.style.height = "500px";
            fixture.rows().prepend(spacer);
            row.addEventListener("contextmenu", event => {
                if (event.target.matches("img")) event.stopImmediatePropagation();
            }, true);
        }""",
        sample,
    )
    trigger = page.locator(f'.messageItem-wrapper[data-id="{mid(1)}"] {TRIGGER}')
    assert not await trigger.evaluate(
        "el => el.getBoundingClientRect().top < el.closest('.scroller').getBoundingClientRect().bottom"
    )
    page.set_default_timeout(1200)
    await session.prepare_recall(mid(1))
    assert await page.get_by_role("menuitem", name="撤回", exact=True).is_visible()


@pytest.mark.parametrize("action", ["remove", "disable"])
async def test_message_menu_dismisses_unavailable_edit(
    site, tmp_path, monkeypatch, action
):
    page, _ = site
    session = PlaywrightFeishuSession(profile(tmp_path), ui())
    session.page = page
    await session.open_conversation(ConversationTarget(url=HOME, conversation_id=GROUP))
    await page.evaluate(
        """action => {
            fixture.insert(6, 1);
            document.addEventListener("contextmenu", () => {
                const edit = document.querySelector('[data-menu-id$="-REEDIT"]');
                if (action === "remove") edit.remove();
                else edit.setAttribute("aria-disabled", "true");
            }, {once:true});
        }""",
        action,
    )
    press = AsyncMock(wraps=page.keyboard.press)
    monkeypatch.setattr(page.keyboard, "press", press)
    page.set_default_timeout(1200)
    with pytest.raises(WebDenied):
        await session.prepare_edit(mid(1), Bubble("An edit", ()))
    press.assert_awaited_once_with("Escape")
    assert await page.get_by_role("menuitem").count() == 0


@pytest.mark.parametrize("site", ["zh-CN", "en-US"], indirect=True)
async def test_prepare_edit_cancels_panel_after_validation_failure(site, tmp_path):
    page, _ = site
    session = PlaywrightFeishuSession(profile(tmp_path), ui(), confirmation_ms=900)
    session.page = page
    await session.open_conversation(ConversationTarget(url=HOME, conversation_id=GROUP))
    await page.evaluate(
        """() => {
            const row = fixture.insert(6, 1);
            const observer = new MutationObserver(() => {
                const panel = row.querySelector(".lark__editor--reedit");
                if (!panel) return;
                observer.disconnect();
                panel.querySelector("button.ud__button--filled-primary").disabled = true;
                panel.querySelector("button.ud__button--outlined").onclick = () => panel.remove();
            });
            observer.observe(row, {childList:true});
        }"""
    )
    bubble = Bubble("An exact edit", ())
    with pytest.raises(WebDenied):
        await session.prepare_edit(mid(1), bubble)
    assert await page.locator(".lark__editor--reedit").count() == 0

    await session.prepare_edit(mid(1), bubble)
    ticket = await session.ticket()
    await session.save_edit()
    assert await session.confirm(ticket, ME, GROUP) == mid(1)


@pytest.mark.parametrize("site", ["zh-CN", "en-US"], indirect=True)
async def test_native_edit_and_recall_acknowledgements(site, tmp_path):
    page, _ = site
    await page.evaluate("() => fixture.insert(6, 1)")
    session = PlaywrightFeishuSession(profile(tmp_path), ui(), confirmation_ms=900)
    session.page = page
    await session.open_conversation(ConversationTarget(url=HOME, conversation_id=GROUP))
    await page.evaluate("""() => {
        window.messageMenus = 0;
        document.addEventListener("contextmenu", () => {
            window.messageMenus++;
            for (const entry of document.querySelectorAll('[role="menuitem"]')) {
                entry.removeAttribute("aria-disabled");
            }
        });
    }""")
    await session.prepare_edit(mid(1), Bubble("An exact edit", ()))
    ticket = await session.ticket()
    await session.save_edit()
    assert await session.confirm(ticket, ME, GROUP) == mid(1)
    await session.prepare_recall(mid(1))
    await session.recall(mid(1))
    await session.confirm_recall(mid(1))
    assert await session.is_recalled(mid(1))
    assert await page.evaluate("window.messageMenus") == 2


@pytest.mark.parametrize(
    ("site", "caption"),
    [("zh-CN", ""), ("en-US", ""), ("zh-CN", "Image caption")],
    indirect=["site"],
)
async def test_filechooser_paths_with_pure_and_mixed_uploads(site, tmp_path, caption):
    page, png = site
    session = PlaywrightFeishuSession(profile(tmp_path), ui(), confirmation_ms=900)
    session.page = page
    await session.open_conversation(ConversationTarget(url=HOME, conversation_id=GROUP))
    assert not await session.separate_bubbles()
    bubble = Bubble(
        caption, ({"name": "sample.png", "mimeType": "image/png", "buffer": png},)
    )
    await session.prepare(bubble)
    scope = f"{EDITOR} .editor-kit-container" if caption else ".file-upload-reconfirm-modal"
    preview = page.locator(scope).locator("img")
    await preview.evaluate(
        """image => {
            const parent = image.parentElement;
            image.remove();
            setTimeout(() => parent.append(image), 250);
        }"""
    )
    ticket = await session.ticket()
    assert await preview.count() == 1
    await session.publish(bubble)
    assert await session.confirm(ticket, ME, GROUP) == mid(1)


async def test_wait_for_previews_tracks_a_replaced_upload_dialog(site, tmp_path):
    page, png = site
    session = PlaywrightFeishuSession(profile(tmp_path), ui())
    session.page = page
    await page.evaluate("""url => {
        const dialog = document.createElement("div");
        dialog.className = "file-upload-reconfirm-modal";
        document.body.append(dialog);
        setTimeout(() => {
            const ready = dialog.cloneNode();
            const img = new Image();
            img.src = url;
            ready.append(img);
            dialog.replaceWith(ready);
        }, 250);
    }""", f"data:image/png;base64,{base64.b64encode(png).decode()}")
    await session._wait_images(page.locator(".file-upload-reconfirm-modal"), 1)


@pytest.mark.parametrize(
    ("suffix", "guessed", "expected"),
    [
        (".webp", None, "image/webp"),
        (".WEBP", None, "image/webp"),
        (".PNG", None, "image/png"),
        (".jpg", None, "image/jpeg"),
        (".JPEG", None, "image/jpeg"),
        (".gif", None, "image/gif"),
        (".bmp", None, "image/bmp"),
        (".avif", None, "image/avif"),
        (".tiff", "image/tiff", "image/tiff"),
        (".unknown", None, "application/octet-stream"),
    ],
)
async def test_image_mime_precedes_platform_guess(
    tmp_path, monkeypatch, suffix, guessed, expected
):
    guess_type = Mock(return_value=(guessed, None))
    monkeypatch.setattr(mimetypes, "guess_type", guess_type)
    image = tmp_path / f"fixture{suffix}"
    image.write_bytes(b"fixture image")
    payload = SourceMessage(
        msg_uid="mime",
        source_id="sample",
        source_created_ms=CREATED,
        ingested_at_ms=CREATED,
        updated_at_ms=CREATED,
        msg_type=MessageType.IMAGE,
        image_assets=(ImageAsset(orig_url="", local_path=str(image), status="ok"),),
    )

    (file,) = _read_files(tmp_path.resolve(), payload).files
    assert file["mimeType"] == expected
    assert file["buffer"] == b"fixture image"
    if suffix in (".tiff", ".unknown"):
        guess_type.assert_called_once_with(image.name)
    else:
        guess_type.assert_not_called()


@pytest.mark.parametrize("missing", ["img", ".ud__modal__footer__btns button"])
async def test_prepare_dismisses_upload_modal_after_timeout(site, tmp_path, missing):
    page, png = site
    session = PlaywrightFeishuSession(profile(tmp_path), ui(), confirmation_ms=900)
    session.page = page
    await session.open_conversation(ConversationTarget(url=HOME, conversation_id=GROUP))
    await page.evaluate(
        """missing => {
            window.uploadFaultApplied = false;
            const observer = new MutationObserver(() => {
                const modal = document.querySelector(".file-upload-reconfirm-modal");
                if (!modal) return;
                observer.disconnect();
                modal.querySelector(".ud__modal__close").onclick = () => modal.remove();
                modal.querySelector(missing).remove();
                window.uploadFaultApplied = true;
            });
            observer.observe(document.body, {childList: true, subtree: true});
        }""",
        missing,
    )
    bubble = Bubble(
        "", ({"name": "sample.png", "mimeType": "image/png", "buffer": png},)
    )
    page.set_default_timeout(1000)
    with pytest.raises(PlaywrightTimeoutError, match="image previews|submit control"):
        await session.prepare(bubble)
    assert await page.evaluate("window.uploadFaultApplied")
    assert (
        await page.locator(".file-upload-reconfirm-modal").filter(visible=True).count()
        == 0
    )

    page.set_default_timeout(5000)
    await session.prepare(bubble)
    ticket = await session.ticket()
    await session.publish(bubble)
    assert await session.confirm(ticket, ME, GROUP) == mid(1)


async def test_compact_editor_splits_text_and_photo(site, tmp_path):
    page, png = site
    await page.locator(".open-inner-editor button").evaluate(
        "button => button.hidden = true"
    )
    acct = profile(tmp_path)
    session = PlaywrightFeishuSession(acct, ui(), confirmation_ms=900)
    session.page = page
    session.start = AsyncMock()
    session.root_process = AsyncMock(return_value=RootProcess(1, 1))
    sender = FeishuRealAccountSender(
        accounts={TARGET.sender_account_id: acct},
        targets={
            (TARGET.target_id, TARGET.sender_account_id): ConversationTarget(
                url=HOME, conversation_id=GROUP
            )
        },
        ui=ui(),
        media_root=tmp_path,
        bubble_interval_s=0.02,
        factory=SimpleNamespace(create=AsyncMock(return_value=session)),
        memory_probe=SimpleNamespace(rss=AsyncMock(return_value=0)),
    )
    image = tmp_path / "fixture.png"
    image.write_bytes(png)
    payload = SourceMessage(
        msg_uid="split",
        source_id="sample",
        source_created_ms=CREATED,
        ingested_at_ms=CREATED,
        updated_at_ms=CREATED,
        raw_text="Text before photo",
        msg_type=MessageType.MIXED,
        image_assets=(ImageAsset(orig_url="", local_path=str(image), status="ok"),),
    )
    try:
        receipt = await sender.send(TARGET, payload)
        decoded = _decode(KEY, TARGET, receipt)
        assert (decoded.chat, decoded.ids) == (GROUP, [mid(1), mid(2)])
        await sender.edit(TARGET, receipt, replace(payload, raw_text="Edited text"))
        assert await page.locator(f'[data-id="{mid(1)}"] .text-only').inner_text() == "Edited text"
        assert await page.locator(f'[data-id="{mid(2)}"] .chat-image__wrapper img').count() == 1
        assert await page.locator(".list_items .messageItem-wrapper").count() == 2
    finally:
        await sender.close()


async def test_cli_builtin_feishu_binding_and_hmac_threshold(tmp_path):
    channel = SourceChannel(
        source_id="f", source_type=SourceType.FEISHU_CHAT, target_endpoint=GROUP
    )
    deployment = Deployment(
        feishu_home_url=HOME,
        real_accounts={TARGET.sender_account_id: profile(tmp_path)},
        conversations={
            (TARGET.target_id, TARGET.sender_account_id): ConversationTarget(
                url=HOME, conversation_id=GROUP
            )
        },
    )
    source = deployment.source(channel, SimpleNamespace(media=SimpleNamespace()))
    assert isinstance(source, FeishuWebSource)
    assert isinstance(source._parser, PlaywrightFeishuPageProtocol)
    custom = SimpleNamespace()
    deployment.feishu_pages[channel.source_id] = custom
    assert (
        deployment.source(channel, SimpleNamespace(media=SimpleNamespace()))._parser
        is custom
    )
    async with AsyncExitStack() as stack, httpx.AsyncClient() as client:
        env = {"FEISHU_RECEIPT_HMAC_KEY": "a" * 31}
        settings = Settings(tmp_path / "unused.db", env, deployment)
        with pytest.raises(ValueError, match="32 UTF-8 bytes"):
            Routes(settings, client, tmp_path, stack).prepare(TARGET)
        env["FEISHU_RECEIPT_HMAC_KEY"] = "a" * 32
        sender = Routes(settings, client, tmp_path, stack).resolve(TARGET)
        assert isinstance(sender, FeishuRealAccountSender)
        assert isinstance(sender._ui, PlaywrightFeishuWebUI)
        assert sender._ui.receipt_key == b"a" * 32
        session = await sender._factory.create(
            deployment.real_accounts[TARGET.sender_account_id], sender._ui
        )
        assert isinstance(session, PlaywrightFeishuSession)


async def test_sidebar_preview_reads_virtual_groups_users_and_assistant_without_clicks(site):
    page, _ = site
    protocol = PlaywrightFeishuPageProtocol()
    await protocol.open_chat(page, GROUP)
    ids = [f"1000000000000000{i:03d}" for i in range(21, 45)]
    await page.evaluate(
        """ids => {
            const feed = document.querySelector("aside");
            feed.style.cssText = "height:160px; overflow-y:auto; position:relative";
            window.clicks = 0;
            const bind = (node, depth, value) => {
                let fiber = {memoizedProps: value};
                while (depth--) fiber = {return: fiber};
                node.__reactFiber$test = fiber;
            };
            const render = () => {
                const start = Math.floor(feed.scrollTop / 40);
                const spacer = document.createElement("div");
                spacer.style.height = (ids.length * 40) + "px";
                spacer.append(document.createElement("span"));
                feed.replaceChildren(spacer);
                ids.slice(start, start + 4).forEach((id, offset) => {
                    const i = start + offset, kind = i % 6;
                    const slot = document.createElement("div");
                    slot.dataset.feedId = id;
                    slot.style.cssText = "position:absolute;top:" + (i * 40) + "px";
                    slot.innerHTML = '<button class="a11y_feed_card_item"><span class="avatarWithBadge"></span>' +
                        '<span class="ud__tag__content"></span></button>';
                    const card = slot.firstElementChild;
                    const preview = {id, name: kind === 4 ? "飞书助手" : "Chat " + i,
                        chatType: [2, 2, 1, 1, 2, null][kind], chatMode: kind === 1 ? 3 : 1, isBot: kind === 3};
                    if (kind === 4) card.lastElementChild.textContent = "官方";
                    bind(card, 4, {value: {feedId: id}});
                    bind(card.firstElementChild, 5, {preview});
                    card.onclick = () => { window.clicks++; fixture.activate(id, true); };
                    feed.append(slot);
                });
            };
            render();
            feed.addEventListener("scroll", render);
        }""", ids,
    )
    chats = await protocol.list_visible_chats(page)
    assert [row["chat_id"] for row in chats] == ids
    assert [row["chat_type"] for row in chats] == ["group", "topic", "direct", "bot", "bot", "unknown"] * 4
    assert await page.evaluate("window.clicks") == 0
    await protocol.open_chat(page, ids[-1])
    assert await page.evaluate("window.clicks") == 1


async def test_autosaved_draft_resets_in_each_verified_destination(site, tmp_path):
    page, _ = site
    session = PlaywrightFeishuSession(profile(tmp_path), ui())
    session.page = page
    target = ConversationTarget(url=HOME, conversation_id=GROUP)
    await session.open_conversation(target)
    await session.prepare(Bubble("Unsubmitted", ()))
    await session.open_conversation(ConversationTarget(url=HOME, conversation_id=OTHER_GROUP))
    with capture_logs() as logs:
        await session.prepare(Bubble("Another chat", ()))
    assert [entry["event"] for entry in logs] == ["auto_cleared_residual_draft"]
    assert await page.locator(".chatEditor [contenteditable=true]").inner_text() == "Another chat"
    await session.open_conversation(target)
    await session.prepare(Bubble("Next message", ()))
    assert await page.locator(".chatEditor [contenteditable=true]").inner_text() == "Next message"


@pytest.mark.parametrize("residual", ["text", "image", "mixed", "escape", "cancel"])
async def test_restarted_sender_clears_residual_before_first_publication(site, tmp_path, residual):
    page, png = site
    dest = ConversationTarget(url=HOME, conversation_id=GROUP)
    previous = PlaywrightFeishuSession(profile(tmp_path), ui())
    previous.page = page
    await previous.open_conversation(dest)
    files = ({"name": "sample.png", "mimeType": "image/png", "buffer": png},)
    await previous.prepare(Bubble(
        "private-canary" if residual in {"text", "mixed"} else "",
        () if residual == "text" else files,
    ))
    draft = page.locator(EDITOR).locator(feishu_real_ui.DRAFT)
    modal = page.locator(feishu_real_ui._UPLOAD_MODAL)
    if residual in {"escape", "cancel", "image"}:
        assert await modal.is_visible()
        if residual == "image":
            await modal.evaluate("""el => {
                const draft = document.querySelector(".chatEditor [contenteditable=true]");
                draft.replaceChildren(el.querySelector("img"));
                el.remove();
            }""")
        elif residual == "escape":
            await modal.evaluate("""el => document.addEventListener("keydown", event => {
                if (event.key === "Escape") el.remove();
            }, {once: true})""")
        else:
            await modal.get_by_role("button", name="取消").evaluate(
                "el => el.onclick = () => el.closest('.file-upload-reconfirm-modal').remove()"
            )
            await draft.evaluate("el => el.textContent = 'private-canary'")
    if residual in {"image", "mixed"}:
        assert await draft.locator("img").count() == 1

    # A fresh process has no fingerprint or handle for the restored composer.
    session = PlaywrightFeishuSession(profile(tmp_path), ui())
    session.page = page
    await session.open_conversation(dest)
    assert not session._unsubmitted
    bubble = Bubble("Only the new message", ())
    with capture_logs() as logs:
        await session.prepare(bubble)
        assert not await modal.count() and not await draft.locator("img").count()
        assert await draft.inner_text() == bubble.text
        ticket = await session.ticket()
        await session.publish(bubble)
        assert await session.confirm(ticket, ME, GROUP) == mid(1)
    assert await page.locator(".messageItem-wrapper").count() == 1
    assert "private-canary" not in repr(logs)
    assert [(e["event"], e["log_level"]) for e in logs] == [("auto_cleared_residual_draft", "warning")]


@pytest.mark.parametrize("intermediate", [False, True])
async def test_shared_sender_recovers_source_document_and_forwards_three_messages(
    site, tmp_path, monkeypatch, intermediate,
):
    page, png = site
    await page.context.add_init_script(
        "document.addEventListener('DOMContentLoaded', () => (" + INSTALL + ")(" + json.dumps(site_arguments(png)) + "));"
    )
    account = profile(tmp_path)
    incoming = asyncio.Queue()
    events = []

    async def new_page():
        # The first independent sender tab invalidates the source JSHandle.
        target = await page.context.new_page()
        if intermediate:
            await page.add_init_script("""
                history.replaceState(null, "", "/intermediate");
                setTimeout(() => history.replaceState(null, "", "/next/messenger/"), 600);
            """)
        await page.reload()
        await page.evaluate('''author => {
            fixture.insert(6, 1, {author, text:"first"});
            fixture.insert(6, 2, {author, text:"second"});
        }''', AUTHOR)
        return target

    session = SimpleNamespace(
        start=AsyncMock(), page=AsyncMock(return_value=page), new_page=AsyncMock(side_effect=new_page),
        close=AsyncMock(return_value=True), root_process=AsyncMock(return_value=RootProcess(1, 1)),
    )
    pool = feishu_web_source.FeishuBrowserPool(SimpleNamespace(create=lambda _: session))
    monkeypatch.setattr(feishu_web_source, "_default_pool", pool)
    tab = feishu_web_source.FeishuBrowserTab(account.user_data_dir)
    browser = PlaywrightFeishuSession(account, ui(), shared_tab=tab)
    memory = SimpleNamespace(rss=AsyncMock(return_value=0))
    sender = FeishuRealAccountSender(
        accounts={TARGET.sender_account_id: account},
        targets={(TARGET.target_id, TARGET.sender_account_id): ConversationTarget(
            url=HOME, conversation_id=OTHER_GROUP,
        )},
        ui=ui(), media_root=tmp_path, memory_probe=memory,
        factory=SimpleNamespace(create=AsyncMock(return_value=browser)),
    )
    hooks = SimpleNamespace(
        read=AsyncMock(return_value=feishu_web_source.RecoveryState(CREATED + 1, None)),
        checkpoint_ingested=AsyncMock(), has_message=AsyncMock(return_value=False),
        session_changed=AsyncMock(side_effect=events.append),
    )
    source = FeishuWebSource(
        parser=PlaywrightFeishuPageProtocol(), media=SimpleNamespace(), recovery=hooks,
        own_account_ids=frozenset({ME}), pool=pool, memory=memory, poll_interval_s=0.03,
    )
    channel = SourceChannel(source_id="stream", source_type=SourceType.FEISHU_CHAT,
                            target_endpoint=GROUP, auth_profile_path=str(account.user_data_dir))
    try:
        await source.start(channel, SimpleNamespace(on_message=incoming.put))
        await page.evaluate('author => fixture.insert(6, 1, {author, text:"first"})', AUTHOR)
        for pos, text in enumerate(("first", "second", "third", "fourth"), 1):
            if pos > 2:
                await page.evaluate(
                    "([n, author, text]) => fixture.insert(6, n, {author, text})", [pos, AUTHOR, text],
                )
            message = await asyncio.wait_for(incoming.get(), 5)
            assert (message.native_msg_id, message.raw_text) == (mid(pos), text)
            receipt = await sender.send(TARGET, SourceMessage(
                msg_uid=message.msg_uid, source_id=channel.source_id, source_created_ms=message.source_created_ms,
                ingested_at_ms=CREATED + 10, updated_at_ms=CREATED + 10, raw_text=message.raw_text,
                msg_type=MessageType.TEXT,
            ))
            decoded = _decode(KEY, TARGET, receipt)
            assert (decoded.chat, decoded.ids) == (OTHER_GROUP, [mid(pos)])
        assert source._page is page and tab.page is not page
        assert incoming.empty() and session.new_page.await_count == 1
        assert [event.reason for event in events] == ["live_ready", "session_interrupted", "live_ready"]
    finally:
        await source.stop()
        await sender.close()


@pytest.mark.parametrize("step", ["menu", "click", "confirm"])
async def test_recall_step_timeout_clears_sender_menu(site, tmp_path, monkeypatch, step):
    page, _ = site
    session = PlaywrightFeishuSession(profile(tmp_path), ui())
    session.page = page
    await session.open_conversation(ConversationTarget(url=HOME, conversation_id=GROUP))
    await page.evaluate('''() => {
        fixture.insert(6, 1);
        document.addEventListener("contextmenu", () => {
            const entry = document.querySelector('[data-menu-id$="-RECALL"]');
            entry.removeAttribute("aria-disabled");
            entry.onclick = () => {};
        });
    }''')
    name = "_RECALL_" + step.upper() + "_S"
    monkeypatch.setattr(feishu_real_ui, name, 0.35)
    if step == "menu":
        original = session._menu

        async def stall(*args):
            await original(*args)
            await asyncio.Future()

        monkeypatch.setattr(session, "_menu", stall)
        op = session.prepare_recall
    else:
        await session.prepare_recall(mid(1))
        if step == "click":
            await page.evaluate('''() => {
                document.querySelector('[data-menu-id$="-RECALL"]').setAttribute("aria-disabled", "true");
            }''')
            op = session.recall
        else:
            await session.recall(mid(1))
            op = session.confirm_recall
    async with asyncio.timeout(2):
        with pytest.raises(TimeoutError):
            await op(mid(1))
    assert session._recall_control is None
    assert await page.get_by_role("menuitem").count() == 0
    assert not await session.is_recalled(mid(1))


async def test_discard_sender_page_drops_stale_ticket_only(site, tmp_path):
    source, png = site
    page = await source.context.new_page()
    await page.goto(HOME)
    await page.evaluate(INSTALL, site_arguments(png))
    session = PlaywrightFeishuSession(profile(tmp_path), ui())
    session.page = page
    await session.open_conversation(ConversationTarget(url=HOME, conversation_id=GROUP))
    await session.prepare(Bubble("unsent", ()))
    await session.ticket()
    assert session._confirmation is not None
    await session.discard_sender_page()
    assert session._confirmation is session._draft is None
    assert page.is_closed() and not source.is_closed()
    assert await source.evaluate("typeof fixture") == "object"


@pytest.mark.parametrize("failure", ["recall_menu", "recall_confirm", "publish_confirm"])
async def test_sender_rebuilds_only_failed_tab(site, tmp_path, monkeypatch, failure):
    source, png = site
    account = profile(tmp_path)
    tabs = []

    async def new_page():
        page = await source.context.new_page()
        await page.goto(HOME)
        await page.evaluate(INSTALL, site_arguments(png))
        if tabs:
            # A fresh document can already show the prior recall as committed.
            await page.evaluate("me => fixture.insert(8, 1, {author:me, recall:true})", ME)
        tabs.append(page)
        return page

    context = SimpleNamespace(
        start=AsyncMock(), page=AsyncMock(return_value=source), new_page=new_page,
        close=AsyncMock(return_value=True), root_process=AsyncMock(return_value=RootProcess(1, 1)),
    )
    pool = feishu_web_source.FeishuBrowserPool(SimpleNamespace(create=lambda _: context))
    monkeypatch.setattr(feishu_web_source, "_default_pool", pool)
    owner = pool.attach(account.user_data_dir)
    generation = await owner.acquire(5)
    assert await generation.page() is source
    sender = FeishuRealAccountSender(
        accounts={TARGET.sender_account_id: account},
        targets={(TARGET.target_id, TARGET.sender_account_id): ConversationTarget(
            url=HOME, conversation_id=GROUP,
        )},
        ui=ui(), media_root=tmp_path, memory_probe=SimpleNamespace(rss=AsyncMock(return_value=0)),
    )
    msg = SourceMessage(
        msg_uid="first", source_id="sample", source_created_ms=CREATED, ingested_at_ms=CREATED,
        updated_at_ms=CREATED, raw_text="First", msg_type=MessageType.TEXT,
    )
    try:
        receipt = await sender.send(TARGET, msg)
        session = sender._accounts[TARGET.sender_account_id].session
        method = {"recall_menu": "prepare_recall", "recall_confirm": "confirm_recall",
                  "publish_confirm": "confirm"}[failure]
        with capture_logs() as logs, monkeypatch.context() as patch:
            patch.setattr(session, method, AsyncMock(side_effect=TimeoutError("token=private-canary")))
            if failure == "publish_confirm":
                with pytest.raises(SendOutcomeUnknown):
                    await sender.send(TARGET, replace(msg, msg_uid="ambiguous", raw_text="Uncertain"))
            else:
                with pytest.raises(MutationOutcomeUnknown):
                    await sender.recall(TARGET, receipt)
        assert any(entry.get("step") == failure for entry in logs)
        assert "private-canary" not in repr(logs)
        assert tabs[0].is_closed() and not source.is_closed()
        assert not owner.sending.locked() and not owner.navigation.locked()
        assert generation.leases == 1 and not generation.retired.done()
        async with asyncio.timeout(6):
            next_receipt = await sender.send(TARGET, replace(msg, msg_uid="next", raw_text="Next"))
        assert _decode(KEY, TARGET, next_receipt).ids == [mid(2)]
        assert len(tabs) == 2 and not tabs[1].is_closed()
        if failure == "recall_confirm":
            probe = AsyncMock(wraps=session.is_recalled)
            monkeypatch.setattr(session, "is_recalled", probe)
            monkeypatch.setattr(session, "prepare_recall", AsyncMock(side_effect=AssertionError))
            await sender.recall(TARGET, receipt)
            probe.assert_awaited_once_with(mid(1))
        assert await source.evaluate("typeof fixture") == "object"
        context.close.assert_not_awaited()
    finally:
        await sender.close()
        await owner.release(generation, 5)
        await pool.detach(owner, 5)


@pytest.mark.parametrize("fault", [
    "existing_draft", "editor_not_ready", "placeholder_missing", "upload_modal_present",
    "chat_not_writable", "draft_verification_failed", "send_button_disabled", "identity_changed",
    "persistent", "draft_stalled", "persistent_draft",
])
async def test_draft_diagnostics_and_single_page_recovery(site, tmp_path, monkeypatch, fault):
    source, png = site
    account = profile(tmp_path)
    pages = []
    retry = fault in {"editor_not_ready", "placeholder_missing", "send_button_disabled", "draft_stalled"}

    async def new_page():
        page = await source.context.new_page()
        await page.goto(HOME)
        await page.evaluate(INSTALL, site_arguments(png))
        pages.append(page)
        return page

    context = SimpleNamespace(
        start=AsyncMock(), page=AsyncMock(return_value=source), new_page=new_page,
        close=AsyncMock(return_value=True), root_process=AsyncMock(return_value=RootProcess(1, 1)),
    )
    pool = feishu_web_source.FeishuBrowserPool(SimpleNamespace(create=lambda _: context))
    monkeypatch.setattr(feishu_web_source, "_default_pool", pool)
    owner = pool.attach(account.user_data_dir)
    generation = await owner.acquire(5)
    assert await generation.page() is source
    sender = FeishuRealAccountSender(
        accounts={TARGET.sender_account_id: account},
        targets={(TARGET.target_id, TARGET.sender_account_id): ConversationTarget(
            url=HOME, conversation_id=GROUP,
        )},
        ui=ui(), media_root=tmp_path, memory_probe=SimpleNamespace(rss=AsyncMock(return_value=0)),
    )
    msg = SourceMessage(
        msg_uid="one", source_id="sample", source_created_ms=CREATED, ingested_at_ms=CREATED,
        updated_at_ms=CREATED, raw_text="New message", msg_type=MessageType.TEXT,
    )
    prepare = PlaywrightFeishuSession.prepare
    inspect = feishu_real_ui.inspect_chat

    async def cause(session, bubble):
        if len(pages) == 1 or fault in {"persistent", "persistent_draft", "upload_modal_present"}:
            page = session.page
            draft = page.locator(EDITOR).locator(feishu_real_ui.DRAFT)
            if fault in {"existing_draft", "draft_stalled", "persistent_draft"}:
                assert not session._unsubmitted
                await draft.evaluate("el => el.textContent = 'private-canary'")
                if fault != "existing_draft":
                    await draft.evaluate("""el => el.addEventListener("keydown", event => {
                        if (event.key === "Backspace") event.preventDefault();
                    })""")
            elif fault in {"editor_not_ready", "persistent"}:
                await draft.evaluate("el => el.remove()")
            elif fault == "placeholder_missing":
                await draft.evaluate("el => el.replaceChildren()")
            elif fault == "upload_modal_present":
                # The sample dialog has no dismissal handler, so both Escape
                # and Cancel fail. Neither attempt may click its send button.
                files = ({"name": "sample.png", "mimeType": "image/png", "buffer": png},)
                await prepare(session, Bubble("", files))
                assert await page.locator(feishu_real_ui._UPLOAD_MODAL).is_visible()
            elif fault in {"identity_changed", "chat_not_writable"}:
                await draft.evaluate("el => el.textContent = 'private-canary'")

                async def changed(p):
                    state = await inspect(p)
                    return dict(state, account=AUTHOR) if fault == "identity_changed" else dict(state, chatable=False)

                monkeypatch.setattr(feishu_real_ui, "inspect_chat", changed)
            elif fault == "draft_verification_failed":
                await draft.evaluate("""el => el.addEventListener("beforeinput", event => {
                    event.preventDefault();
                    event.stopImmediatePropagation();
                    el.textContent = "partial";
                }, {capture: true, once: true})""")
            elif fault == "send_button_disabled":
                await page.locator(".chatEditor .toolbar-item-submit-button button").evaluate(
                    "el => el.disabled = true"
                )
        await prepare(session, bubble)

    monkeypatch.setattr(PlaywrightFeishuSession, "prepare", cause)
    try:
        with capture_logs() as logs:
            if retry or fault == "existing_draft":
                receipt = await sender.send(TARGET, msg)
                assert _decode(KEY, TARGET, receipt).ids == [mid(1)]
                if retry:
                    assert len(pages) == 2 and pages[0].is_closed()
                else:
                    assert len(pages) == 1 and not pages[0].is_closed()
                    assert [e["event"] for e in logs] == ["auto_cleared_residual_draft"]
            else:
                code = {"persistent": "editor_not_ready", "persistent_draft": "existing_draft"}.get(fault, fault)
                with pytest.raises(SendRejected, match=f"draft: {code}"):
                    await sender.send(TARGET, msg)
                rebuilt = fault in {"persistent", "persistent_draft", "upload_modal_present"}
                assert len(pages) == (2 if rebuilt else 1)
                assert sum(e["event"] == "Feishu rebuilding sender before publication" for e in logs) == int(rebuilt)
                assert code in repr(logs)
                assert not await pages[-1].locator(".messageItem-wrapper").count()
        assert "private-canary" not in repr(logs)
        if fault == "persistent_draft":
            assert "请人工检查清空" in repr(logs)
        if fault in {"identity_changed", "chat_not_writable", "persistent_draft"}:
            assert await pages[-1].locator(EDITOR).locator(feishu_real_ui.DRAFT).inner_text() == "private-canary"
        assert not source.is_closed() and not owner.navigation.locked() and not owner.sending.locked()
        assert generation.leases == 1
    finally:
        await sender.close()
        await owner.release(generation, 5)
        await pool.detach(owner, 5)


@pytest.mark.parametrize("transition", ["settles", "fallback", "foreign", "wrong-account"])
async def test_source_resume_trusted_intermediate_path(site, transition):
    page, png = site
    protocol = PlaywrightFeishuPageProtocol()
    await protocol.open_chat(page, OTHER_GROUP)
    await page.context.add_init_script(
        "document.addEventListener('DOMContentLoaded', () => (" + INSTALL + ")(" + json.dumps(site_arguments(png)) + "));"
    )
    await page.reload()
    await page.evaluate("history.replaceState(null, '', '/intermediate')")
    if transition == "foreign":
        await page.route("https://other.feishu.cn/**", lambda route: route.fulfill(body="other"))
        await page.goto("https://other.feishu.cn/intermediate")
        with pytest.raises(SourceError, match="feishu_tenant_mismatch"):
            await protocol.resume_chat(page)
        assert page.url == "https://other.feishu.cn/intermediate"
        return
    if transition == "settles":
        await page.evaluate("""() => {
            window.sameDocument = true;
            setTimeout(() => history.replaceState(null, "", "/next/messenger/"), 200);
        }""")
    if transition == "wrong-account":
        protocol._account = AUTHOR
        with pytest.raises(SourceError, match="feishu_account_identity_mismatch"):
            await protocol.resume_chat(page)
        assert protocol._account == AUTHOR
        return
    async with asyncio.timeout(6):
        await protocol.resume_chat(page)
    assert page.url == HOME and await protocol.probe(page) == "ready"
    assert await page.evaluate("!!window.sameDocument") == (transition == "settles")
    assert (await feishu_real_ui.inspect_chat(page))["chat"] == OTHER_GROUP


async def test_source_observer_precedes_history_sender_and_reentrant_recall(site, tmp_path, monkeypatch):
    page, _ = site
    directory = profile(tmp_path).user_data_dir
    context = SimpleNamespace(
        start=AsyncMock(), page=AsyncMock(return_value=page), new_page=page.context.new_page,
        close=AsyncMock(return_value=True), root_process=AsyncMock(return_value=RootProcess(1, 1)),
    )
    pool = feishu_web_source.FeishuBrowserPool(SimpleNamespace(create=lambda _: context))
    monkeypatch.setattr(feishu_web_source, "_default_pool", pool)
    sender = feishu_web_source.FeishuBrowserTab(directory)
    observing, proceed = asyncio.Event(), asyncio.Event()
    calls = []
    parser = PlaywrightFeishuPageProtocol()
    observer = SimpleNamespace(poll=AsyncMock(return_value=()), close=AsyncMock())

    async def install(p):
        observing.set()
        await proceed.wait()
        calls.append("installed")
        return observer

    async def poll():
        observer.poll.side_effect = None
        return (Recall(mid(1), CREATED + 100),)

    async def recall(**kwargs):
        await feishu_web_source.wait_for_profile(directory)
        await sender.start(3)
        calls.append("recalled")
        await sender.release(3)

    observer.poll.side_effect = poll
    monkeypatch.setattr(parser, "observe", install)
    hooks = SimpleNamespace(
        read=AsyncMock(return_value=feishu_web_source.RecoveryState(CREATED, None)),
        has_message=AsyncMock(return_value=True), session_changed=AsyncMock(),
    )
    source = FeishuWebSource(
        parser=parser, media=SimpleNamespace(), recovery=hooks, pool=pool,
        memory=SimpleNamespace(rss=AsyncMock(return_value=0)),
    )
    channel = SourceChannel(source_id="stream", source_type=SourceType.FEISHU_CHAT,
                            target_endpoint=GROUP, auth_profile_path=str(directory))
    starting = asyncio.create_task(source.start(channel, SimpleNamespace(on_recall=recall)))
    try:
        await asyncio.wait_for(observing.wait(), 5)
        pending = asyncio.create_task(feishu_web_source.wait_for_profile(directory))
        await asyncio.sleep(0.02)
        assert not pending.done()
        proceed.set()
        await asyncio.wait_for(asyncio.gather(starting, pending), 5)
        assert calls == ["installed", "recalled"]
        assert not sender.profile.navigation.locked() and not page.is_closed()
    finally:
        proceed.set()
        await source.stop()
        await sender.close(5)


async def test_idle_sender_rebinds_memory_and_page_after_rotation(site, tmp_path, monkeypatch):
    source, _ = site
    directory = profile(tmp_path).user_data_dir
    sessions = [
        SimpleNamespace(
            start=AsyncMock(), new_page=source.context.new_page, page=AsyncMock(return_value=source),
            close=AsyncMock(return_value=True), root_process=AsyncMock(return_value=RootProcess(pid, pid)),
        )
        for pid in (11, 22)
    ]
    pool = feishu_web_source.FeishuBrowserPool(SimpleNamespace(create=Mock(side_effect=sessions)))
    monkeypatch.setattr(feishu_web_source, "_default_pool", pool)
    owner = pool.attach(directory)
    sender = feishu_web_source.FeishuBrowserTab(directory)
    current = await owner.acquire(5)
    try:
        await current.page()
        old = await sender.start(5)
        assert await sender.root_identity() == (11, 11)
        await sender.release(5)
        current.retire("memory_restart")
        await owner.release(current, 5)
        assert sender.generation is sender.page is None
        current = await owner.acquire(5)
        await current.page()
        assert await sender.root_identity() == (22, 22)
        assert sender.generation is current and sender.page is None
        new = await sender.start(5)
        assert new is not old and new is not source
        assert await sender.root_identity() == (22, 22)
        sessions[0].root_process.assert_awaited_once()
    finally:
        await sender.close(5)
        await owner.release(current, 5)
        await pool.detach(owner, 5)
