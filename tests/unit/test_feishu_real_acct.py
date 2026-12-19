"""Offline Task 23 acceptance. All browser locators below describe a synthetic page."""

import ast
import asyncio
import inspect
import json
from dataclasses import asdict, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from playwright import async_api

from fwd.adapters.db.connection import open_database
from fwd.adapters.db.sqlite_repos import SQLiteRepositoryStore
from fwd.adapters.senders import feishu_real_acct as web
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
    ImageAsset,
    MessageType,
    SenderType,
    SessionStatus,
    SourceChannel,
    SourceMessage,
    SourceType,
)
from fwd.ports.sender_adapter import (
    MutationOutcomeUnknown,
    MutationRejected,
    SendAccountOffline,
    SendOutcomeUnknown,
    SendRejected,
    SendRetryable,
)
from fwd.ports.source_adapter import EditedMessage, IncomingMessage

BASE = "https://fixture.invalid"
A = ForwardTarget(
    target_id="group", sender_account_id="a", sender_type=SenderType.FEISHU_REAL_ACCOUNT
)
B = replace(A, target_id="other", sender_account_id="b")
BODY = '  新版😀\r\n\n"\\ token=customer-text  '
DIRTY = "<private HTML> Cookie: sid=private-fixture"
LIMIT = 10_485_760


def message(text=BODY, images=()):
    kind = (
        MessageType.MIXED
        if text and images
        else MessageType.IMAGE
        if images
        else MessageType.TEXT
    )
    return SourceMessage(
        msg_uid="uid",
        source_id="s",
        msg_type=kind,
        raw_text=text,
        source_created_ms=0,
        ingested_at_ms=0,
        updated_at_ms=0,
        image_assets=images,
    )


def config():
    return web.FeishuWebUI(
        trusted_origins=frozenset([BASE]),
        home_url=BASE + "/home",
        login_urls=frozenset([BASE + "/login"]),
        history_url=lambda chat: BASE + "/history/" + chat,
        receipt_key=bytes(range(32)),
        login_panel="login",
        account="account",
        conversation="chat",
        identity_attr="id",
        muted="muted",
        separate_bubbles="split",
        clear_draft="clear",
        empty_draft="empty",
        composer="input",
        upload="upload",
        ready_draft="ready",
        publish="publish",
        ticket="ticket",
        ticket_attr="correlation",
        acknowledged=lambda t: "ack/" + t,
        message=lambda mid: "row/" + mid,
        tombstone=lambda mid: "gone/" + mid,
        author_attr="author",
        conversation_attr="chat",
        message_id_attr="mid",
        edit_open="edit",
        edit_denied="no-edit",
        edit_save="save",
        recall_action="withdraw",
        recall_denied="no-recall",
        file_selection_auto_sends=False,
    )


class Locator:
    def __init__(self, page, selector):
        self.p = page
        self.s = selector

    def locator(self, selector):
        return Locator(self.p, self.s + "/" + selector)

    async def count(self):
        if self.s.startswith("ack/"):
            return int(self.s[4:] in self.p.acks)
        if self.s.startswith("gone/"):
            return int(self.s[5:] in self.p.gone)
        return int(await self.is_visible())

    async def is_visible(self):
        if self.s == "empty":
            return not (self.p.text or self.p.files)
        return self.s in self.p.flags or self.s.split("/")[-1] in self.p.flags

    async def get_attribute(self, attr):
        p = self.p
        if self.s == "account":
            return p.identity
        if self.s == "chat":
            return p.chat
        if self.s == "ticket":
            return str(p.serial + 1)
        mid = self.s.split("/")[1]
        if self.s.startswith("ack/"):
            mid = p.acks[mid]
        if attr == "mid":
            return None if "missing" in p.flags else mid
        if attr == "author":
            return "stranger" if "wrong-author" in p.flags else p.identity
        assert attr == "chat"
        return p.chat

    async def wait_for(self, **kwargs):
        await self.p.event("wait:" + self.s)
        if self.s.startswith("row/") and self.s[4:] not in self.p.rows:
            raise TimeoutError(DIRTY)
        if self.s == "ready":
            assert self.p.text or self.p.files
        elif self.s == "empty":
            assert await self.is_visible()
        elif self.s.startswith(("ack/", "gone/")) and not await self.count():
            raise TimeoutError(DIRTY)

    async def click(self):
        p = self.p
        await p.event("click:" + self.s)
        if self.s == "clear":
            p.text, p.files = "", []
        elif self.s in ("save", "publish"):
            p.commit(self.s)
        elif self.s.endswith("/edit"):
            p.editing = self.s.split("/")[1]
            p.text, p.files = p.rows[p.editing]
        elif self.s.endswith("/withdraw"):
            mid = self.s.split("/")[1]
            assert mid in p.rows and mid not in p.gone
            p.withdrawals.append(mid)
            p.gone.add(mid)
        else:
            pytest.fail(self.s)

    async def fill(self, text):
        assert self.s == "input"
        self.p.text = text

    async def press(self, key):
        assert self.s == "input" and key == "Enter"
        self.p.commit("publish")

    async def set_input_files(self, files):
        assert self.s == "upload"
        await self.p.event("upload")
        self.p.files = [f["buffer"] for f in files]
        if self.p.w.auto:
            self.p.commit("publish")


class Page:
    def __init__(self, world, name):
        self.w = world
        self.name = name
        self.identity = "user-" + name
        self.chat = "chat-" + name
        self.flags = set()
        self.url = "about:blank"
        self.serial = 0
        self.acks = {}
        self.rows = {}
        self.gone = set()
        self.withdrawals = []
        self.posts = []
        self.edits = []
        self.editing = ""
        self.text, self.files = "old draft", [b"old file"]
        self.events = []
        self.hook = None
        self.redirect = None

    async def event(self, name):
        self.events.append(name)
        if self.hook:
            await self.hook(name)

    def commit(self, action):
        self.serial += 1
        mid = self.editing if action == "save" else f"msg-{self.serial}"
        self.acks[str(self.serial)] = mid
        self.rows[mid] = self.text, self.files
        (self.posts if action == "publish" else self.edits).append(self.rows[mid])
        self.text, self.files, self.editing = "", [], ""

    async def goto(self, url, **kwargs):
        await self.event("goto:" + url)
        self.url = self.redirect or url

    def locator(self, selector):
        return Locator(self, selector)


class Context:
    def __init__(self, p):
        self.p = p

    async def new_page(self):
        await self.p.event("page")
        return self.p

    async def close(self):
        await self.p.event("close")


class Driver:
    def __init__(self, w):
        self.w = w
        self.chromium = self
        self.p = None

    async def start(self):
        return self

    async def launch_persistent_context(self, path, *, headless, locale, args):
        assert headless and args[0].startswith("--fwd-session=")
        assert locale == "zh-CN"
        self.p = self.w.pages[path.name]
        await self.p.event("launch")
        return Context(self.p)

    async def stop(self):
        if self.p:
            await self.p.event("stop")


class World:
    def __init__(self, root, patch):
        self.root = root
        self.auto = False
        self.pages = {key: Page(self, key) for key in ("a", "b")}
        self.ui = config()
        self.accounts = {
            key: web.AccountProfile(
                user_data_dir=root / key, expected_account_id=p.identity
            )
            for key, p in self.pages.items()
        }
        self.targets = {
            (t.target_id, t.sender_account_id): web.ConversationTarget(
                url=BASE + "/send/" + t.sender_account_id,
                conversation_id="chat-" + t.sender_account_id,
            )
            for t in (A, B)
        }
        self.rss = 0
        self.exited = True
        self.samples = []
        self.ticks = asyncio.Queue()
        self.intervals = []
        self.ms = 0
        self.senders = []
        patch.setattr(async_api, "async_playwright", lambda: Driver(self))
        patch.setattr(
            web, "_find_root", lambda path, tag: web.RootProcess(ord(path.name), 1.0)
        )
        patch.setattr(web, "_exited", lambda root: self.exited)
        self.sender = self.make()

    async def sleep(self, seconds):
        if seconds == 30:
            await self.ticks.get()
        else:
            self.intervals.append(seconds)
            await asyncio.sleep(0)

    async def measure(self, root):
        self.samples.append(root.pid)
        if isinstance(self.rss, Exception):
            raise self.rss
        return self.rss

    def make(self, **override):
        args = dict(
            accounts=self.accounts,
            targets=self.targets,
            ui=self.ui,
            media_root=self.root,
            memory_probe=SimpleNamespace(rss=self.measure),
            clock=lambda: self.ms / 1000,
            sleep=self.sleep,
        )
        sender = web.FeishuRealAccountSender(**(args | override))
        self.senders.append(sender)
        return sender

    def image(self, name="one.png", data=b"one"):
        path = self.root / name
        path.write_bytes(data)
        return ImageAsset(orig_url="private", local_path=str(path), status=" OK ")

    @property
    def a(self):
        return self.pages["a"]


@pytest.fixture
async def w(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch)
    yield world
    for sender in world.senders:
        await sender.close()


def assert_safe(error):
    assert error.value.__cause__ is None and error.value.__context__ is None
    assert all(s not in str(error.value) for s in (BODY, DIRTY, BASE))


@pytest.mark.parametrize(
    "case", ["exact", "alias", "child", "parent", "empty", "blank"]
)
def test_profiles(w, case):
    new = {
        "exact": w.root / "a",
        "alias": w.root / "x" / ".." / "a",
        "child": w.root / "a" / "child",
        "parent": w.root,
        "empty": w.root / "free",
        "blank": w.root / "free",
    }[case]
    key = {"blank": " ", "empty": ""}.get(case, "second")
    with pytest.raises(ValueError):
        w.make(
            accounts={
                "a": w.accounts["a"],
                key: replace(w.accounts["b"], user_data_dir=new),
            }
        )


@pytest.mark.parametrize(
    "param", ["memory_limit_bytes", "bubble_interval_s", "idle_check_s", "timeout_s"]
)
@pytest.mark.parametrize("value", [0, -1, True, float("nan"), float("inf")])
def test_numeric_options(w, param, value):
    with pytest.raises(ValueError):
        w.make(**{param: value})


@pytest.mark.parametrize("cid", ["", " ", "../../x", "x%2fy", "x\\y", "x\0y", "x\n"])
def test_bad_conversation(w, cid):
    with pytest.raises(ValueError):
        web.ConversationTarget(url=BASE, conversation_id=cid)


async def test_initialization_routes_and_privacy(w):
    assert all(asdict(w.sender.capabilities).values()) and w.sender._watcher is None
    for obj in (w.ui, w.sender, w.accounts["a"], w.targets["group", "a"]):
        assert all(s not in repr(obj) for s in (BASE, str(w.root), "user-a", BODY))
    for t in (
        replace(A, sender_account_id=""),
        replace(A, sender_account_id="unknown"),
        replace(A, sender_type=SenderType.FEISHU_WEBHOOK),
        replace(A, target_id="absent"),
    ):
        with pytest.raises(SendRejected):
            await w.sender.send(t, message())
    assert not w.a.events
    w.targets.clear()
    w.accounts.clear()
    assert await w.sender.send(A, message())


@pytest.mark.parametrize(
    "split,body,expected",
    [
        (False, BODY, [(BODY, [b"one", b"two"])]),
        (True, BODY, [(BODY, []), ("", [b"one"]), ("", [b"two"])]),
        (True, "", [("", [b"one"]), ("", [b"two"])]),
    ],
)
async def test_bubbles_and_receipts(w, split, body, expected):
    if split:
        w.a.flags.add("split")
    msg = message(body, (w.image(), w.image("two.png", b"two")))
    receipt = await w.sender.send(A, msg)
    assert w.a.posts == expected
    assert w.intervals == [1.5] * (len(expected) - 1)
    assert "click:clear" in w.a.events
    assert json.loads(receipt.split(".", 2)[-1])[:4] == [
        "a",
        "group",
        "chat-a",
        list(w.a.rows),
    ]
    assert (".v2." if split and body else ".v1.") in receipt and BASE not in receipt
    if split and body:
        changed = message("edited", (w.image("different.png", b"changed"), msg.image_assets[1]))
        with pytest.raises(MutationRejected):
            await w.sender.edit(A, receipt, changed)
        assert not w.a.edits
    second = await w.sender.send(A, msg)
    assert second != receipt and w.a.posts == expected * 2


@pytest.mark.parametrize(
    "case",
    ["empty", "status", "no_path", "large", "outside", "directory", "zero", "limit"],
)
async def test_payload_preflight(w, case):
    asset = w.image()
    path = Path(asset.local_path)
    if case in ("limit", "large", "zero"):
        with path.open("wb") as f:
            f.truncate({"limit": LIMIT, "large": LIMIT + 1, "zero": 0}[case])
    elif case == "outside":
        asset = replace(asset, local_path=str(Path(__file__).resolve()))
    elif case == "directory":
        asset = replace(asset, local_path=str(w.root))
    elif case == "status":
        asset = replace(asset, status="bad")
    elif case == "no_path":
        asset = replace(asset, local_path=" ")
    msg = message("", () if case == "empty" else (asset,))
    if case == "limit":
        await w.sender.send(A, msg)
        assert len(w.a.posts[0][1][0]) == LIMIT
    else:
        with pytest.raises(SendRejected) as err:
            await w.sender.send(A, msg)
        assert_safe(err)
        assert not w.a.events


async def test_directory_link_escape(w):
    import os
    import subprocess

    root = w.root / "managed"
    root.mkdir()
    outside = w.root / "outside"
    outside.mkdir()
    (outside / "private").write_bytes(b"x")
    link = root / "link"
    if os.name == "nt":
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(outside)],
            check=True,
            capture_output=True,
        )
    else:
        link.symlink_to(outside, target_is_directory=True)
    try:
        asset = ImageAsset(orig_url="", local_path=str(link / "private"), status="ok")
        with pytest.raises(SendRejected):
            await w.make(media_root=root).send(A, message("", (asset,)))
        assert not w.a.events
    finally:
        if os.name == "nt":
            link.rmdir()
        else:
            link.unlink()


@pytest.mark.parametrize(
    "case,kind",
    [
        ("wrong-account", SendRejected),
        ("wrong-chat", SendRejected),
        ("untrusted", SendRejected),
        ("muted", SendRejected),
        ("login", SendAccountOffline),
        ("login-url", SendAccountOffline),
        ("loading", SendRetryable),
        ("missing", SendOutcomeUnknown),
        ("wrong-author", SendOutcomeUnknown),
    ],
)
async def test_browser_evidence(w, case, kind):
    w.a.flags.add(case)
    if case == "wrong-account":
        w.a.identity = "stranger"
    if case == "wrong-chat":
        w.a.chat = "stranger"
    if case in ("untrusted", "login-url"):
        w.a.redirect = (
            "https://elsewhere.invalid/login"
            if case == "untrusted"
            else BASE + "/login?next=private"
        )
    if case == "loading":
        w.a.hook = fail_at("wait:ready")
    with pytest.raises(kind) as err:
        await w.sender.send(A, message())
    assert_safe(err)
    assert len(w.a.posts) == int(kind is SendOutcomeUnknown)


def fail_at(step, exc=TimeoutError):
    async def hook(event):
        if event == step:
            raise exc(DIRTY)

    return hook


@pytest.mark.parametrize("cancel", [False, True])
@pytest.mark.parametrize(
    "step,n",
    [("wait:ready", 0), ("click:publish", 0), ("wait:ack/1", 1), ("wait:ack/2", 2)],
)
async def test_phase_failure(w, cancel, step, n):
    w.a.flags.add("split")
    w.a.hook = fail_at(step, asyncio.CancelledError if cancel else web.LoginRequired)
    expected = (
        asyncio.CancelledError
        if cancel
        else SendAccountOffline
        if step == "wait:ready"
        else SendOutcomeUnknown
    )
    with pytest.raises(expected):
        await w.sender.send(A, message(images=(w.image(),)))
    assert len(w.a.posts) == n


async def test_auto_file_publish_boundary(w):
    w.auto = True
    sender = w.make(ui=replace(w.ui, file_selection_auto_sends=True))
    w.a.hook = fail_at("upload")
    with pytest.raises(SendOutcomeUnknown):
        await sender.send(A, message(images=(w.image(),)))
    assert not w.a.posts
    w.a.hook = None
    await sender.send(A, message(images=(w.image(),)))
    assert w.a.posts == [(BODY, [b"one"])] and "click:publish" not in w.a.events
    await w.make(ui=replace(w.ui, publish=None)).send(A, message())
    assert w.a.posts[-1] == (BODY, [])


async def test_online_probe(w):
    assert await w.sender.check_account_online("a")
    w.a.flags.add("login")
    assert not await w.sender.check_account_online("a")
    w.a.flags.clear()
    w.a.identity = "stranger"
    assert not await w.sender.check_account_online("a")
    assert not await w.sender.check_account_online("")
    assert not w.a.posts


async def test_account_lock_and_shutdown(w):
    started, release = asyncio.Event(), asyncio.Event()

    async def stall(event):
        if event == "wait:ack/1":
            started.set()
            await release.wait()

    w.a.hook = stall
    first = asyncio.create_task(w.sender.send(A, message()))
    await started.wait()
    queued = asyncio.create_task(w.sender.send(A, message("second")))
    assert await w.sender.send(B, message())
    assert not queued.done() and len(w.a.posts) == 1
    release.set()
    assert await first != await queued
    assert w.a.posts == [(BODY, []), ("second", [])]
    await asyncio.gather(w.sender.close(), w.sender.close())
    assert w.sender._watcher is None
    with pytest.raises(SendRejected):
        await w.sender.send(A, message())


async def test_tamper_and_history(w):
    receipt = await w.sender.send(A, message())
    historical = w.make(targets={})
    for invalid in (
        "",
        "http://elsewhere",
        receipt.replace("chat-a", "chat-b"),
        receipt.replace("msg-1", "msg-2"),
        receipt.replace(".v1.", ".v2."),
    ):
        with pytest.raises(MutationRejected) as err:
            await historical.recall(A, invalid)
        assert_safe(err)
    with pytest.raises(MutationRejected):
        await historical.edit(B, receipt, message())
    await historical.edit(A, receipt, message("new"))
    await historical.recall(A, receipt)
    await historical.recall(A, receipt)
    assert w.a.edits == [("new", [])] and w.a.withdrawals == ["msg-1"]
    assert w.a.url == BASE + "/history/chat-a"


@pytest.mark.parametrize("delta,opens", [(-1, 1), (0, 1), (1, 2)])
async def test_rss_boundary(w, delta, opens):
    w.rss = 1_610_612_736 + delta
    await w.sender.send(A, message())
    assert w.a.events.count("launch") == opens and len(w.samples) == 2
    if delta > 0:
        assert (
            w.a.events.index("wait:ack/1")
            < w.a.events.index("close")
            < w.a.events.index("stop")
        )
        assert w.a.url == w.ui.home_url


@pytest.mark.parametrize("background", [False, True])
async def test_idle_restart(w, background):
    assert await w.sender.check_account_online("a")
    w.rss = 1_610_612_737
    reopened = asyncio.Event()

    async def observe(step):
        if step == "goto:" + w.ui.home_url:
            reopened.set()

    w.a.hook = observe
    if background:
        w.ticks.put_nowait(True)
        await asyncio.wait_for(reopened.wait(), 2)
    else:
        await w.sender.run_idle_memory_check()
    assert w.a.events.count("launch") == 2 and not w.a.posts


async def test_busy_recycle_and_isolation(w):
    w.a.flags.add("split")

    async def busy(step):
        if step == "wait:ack/1":
            w.rss = 1_610_612_737
            await w.sender.run_idle_memory_check()
            w.rss = 0
            assert "close" not in w.a.events

    w.a.hook = busy
    w.exited = False
    receipt = await w.sender.send(A, message(images=(w.image(),)))
    assert w.a.events.index("wait:ack/2") < w.a.events.index("close")
    assert receipt and len(w.a.posts) == 2
    with pytest.raises(SendRejected):
        await w.sender.send(A, message())
    assert w.a.events.count("launch") == 1 and await w.sender.send(B, message())


async def test_reopen_failure_and_cancelled_partial_start(w):
    w.rss = 1_610_612_737

    async def fail_reopen(step):
        if step == "page" and "close" in w.a.events:
            raise OSError(DIRTY)

    w.a.hook = fail_reopen
    assert await w.sender.send(A, message())
    assert w.a.events.count("stop") == 2
    w.rss = 0
    w.a.hook = fail_at("page", asyncio.CancelledError)
    with pytest.raises(asyncio.CancelledError):
        await w.sender.send(A, message())
    assert w.a.events.count("stop") == 3
    w.a.hook = None
    assert await w.sender.send(A, message())
    await w.sender.close()
    await w.sender.close()
    assert w.a.events.count("launch") == w.a.events.count("stop") == 4


async def test_probe_failure_redaction(w, capsys, caplog):
    w.rss = OSError(DIRTY)
    await w.sender.send(A, message())
    assert "close" not in w.a.events
    logs = capsys.readouterr().out + caplog.text
    assert "memory sample unavailable" in logs
    assert all(s not in logs for s in (BODY, BASE, DIRTY, str(w.root)))
    w.rss = 1_610_612_737
    await w.sender.run_idle_memory_check()
    assert w.a.events.count("launch") == 2


async def test_retryable_send_logs_stage_and_safe_summary(w, monkeypatch, capsys, caplog):
    private = "synthetic-secret-in-error"
    monkeypatch.setattr(w.sender, "_open", AsyncMock(side_effect=RuntimeError("token=" + private + " at " + BASE)))
    with pytest.raises(SendRetryable, match="navigation: unavailable"):
        await w.sender.send(A, message())
    logs = capsys.readouterr().out + caplog.text
    assert "navigation" in logs and "RuntimeError" in logs and "****" in logs
    assert private not in logs and BASE not in logs


def test_psutil_process_tree(tmp_path, monkeypatch):
    def process(pid, born, args, rss):
        return Mock(
            pid=pid,
            create_time=Mock(return_value=born),
            cmdline=Mock(return_value=args),
            memory_info=Mock(return_value=SimpleNamespace(rss=rss)),
            is_running=Mock(return_value=True),
        )

    tag = "--fwd-session=test"
    root = process(10, 1, ["chromium", tag, "--user-data-dir=" + str(tmp_path)], 100)
    child = process(11, 2, ["chromium", "--type=renderer", *root.cmdline()[1:]], 200)
    other = process(
        12, 1, ["chromium", "--user-data-dir=" + str(tmp_path / "other")], 999
    )
    root.children.return_value = [child, child]
    parent = Mock(children=Mock(return_value=[root, child, other]))
    monkeypatch.setattr(
        web._psutil, "Process", lambda pid=None: parent if pid is None else root
    )
    identity = web._find_root(tmp_path, tag)
    assert identity == web.RootProcess(10, 1)
    assert (
        web.PsutilMemoryProbe._measure(identity) == 300
        and child.memory_info.call_count == 1
    )
    root.create_time.return_value = 3
    with pytest.raises(RuntimeError):
        web.PsutilMemoryProbe._measure(identity)
    assert web._exited(identity)
    root.kill.assert_not_called()
    other.kill.assert_not_called()


def test_physical_boundary():
    import sys

    for node in ast.walk(ast.parse(inspect.getsource(web))):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names = (
                [n.name for n in node.names]
                if isinstance(node, ast.Import)
                else [node.module]
            )
            for name in names:
                assert (
                    name.partition(".")[0] in sys.stdlib_module_names
                    or name
                    in ("structlog", "playwright.async_api", "fwd.ports.sender_adapter")
                    or name.startswith("fwd.domain.")
                )


class Scenario:
    def __init__(self, world, path):
        self.w = world
        self.store = SQLiteRepositoryStore(path)
        self.alerts = []
        self.ms = 0
        self.alert_service = AlertService(
            self.store, primary=self, fallback=AsyncMock(), clock_ms=lambda: self.ms
        )
        self.mutations = MutationService(
            self.store,
            resolve_sender=lambda _: world.sender,
            alerts=self.alert_service,
            clock_ms=lambda: self.ms,
        )

    async def send_alert(self, *, redacted_text):
        self.alerts.append(redacted_text)

    def dispatcher(self):
        async def advance(seconds):
            self.ms += round(seconds * 1000)

        return Dispatcher(
            self.store,
            resolve_sender=lambda _: self.w.sender,
            alerts=self.alert_service,
            clock_ms=lambda: self.ms,
            monotonic=lambda: self.ms / 1000,
            sleep=advance,
        )

    async def configure(self, targets):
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
            await repo.save_source_config(
                SourceChannel(
                    source_id="s",
                    source_type=SourceType.FEISHU_CHAT,
                    target_endpoint="upstream",
                )
            )
            await repo.save_rule(
                ForwardRule(
                    rule_id="r",
                    customer_id="c",
                    source_id="s",
                    targets=targets,
                    dispatch_mode=DispatchMode.PARALLEL,
                    effective_start_time_ms=0,
                    rule_updated_at_ms=0,
                    include_keywords=("新版",),
                )
            )

    async def ingest(self, msg, uid="uid"):
        intake = IngestionService(
            self.store, record_skip=pytest.fail, clock_ms=lambda: self.ms
        )
        await intake.on_message(
            IncomingMessage(
                source_id="s",
                msg_uid=uid,
                native_msg_id=uid,
                source_created_ms=0,
                msg_type=msg.msg_type,
                raw_text=msg.raw_text,
                image_assets=msg.image_assets,
                sender_id="author",
            )
        )

    async def tasks(self, uid="uid"):
        async with self.store.transaction() as repo:
            return await repo.tasks_for_message(uid)

    async def pending(self):
        async with self.store.transaction() as repo:
            [sync] = await repo.list_target_syncs("uid")
            return sync.pending

    async def edit(self, body):
        await self.mutations.on_edit(
            EditedMessage(
                source_id="s",
                native_msg_id="uid",
                updated_at_ms=1,
                sender_id="author",
                sender_name="",
                msg_type=MessageType.TEXT,
                raw_text=body,
                image_assets=(),
            )
        )

    async def recall(self):
        await self.mutations.on_recall(
            source_id="s", native_msg_id="uid", updated_at_ms=1
        )


@pytest.fixture
async def db(w, tmp_path):
    with TemporaryDirectory(dir=tmp_path) as folder:
        path = Path(folder) / "task23.db"
        async with open_database(path) as conn:
            assert await conn.execute_fetchall("PRAGMA journal_mode") == [("wal",)]
            assert await conn.execute_fetchall("PRAGMA foreign_keys") == [(1,)]
        scenario = Scenario(w, path)
        await scenario.configure((A,))
        yield scenario
    assert not path.parent.exists()


@pytest.mark.parametrize("case", ["receipt", "degraded", "all_bad", "retry"])
async def test_dispatch_result(db, w, case):
    asset = w.image()
    bad = replace(asset, status="failed", local_path="")
    msg = {
        "degraded": message(images=(asset, bad)),
        "all_bad": message("", (bad,)),
    }.get(case, message())
    await db.ingest(msg)
    dispatcher = db.dispatcher()
    attempts = []

    async def record(step):
        if step.startswith("goto:"):
            attempts.append(db.ms)
            if case == "retry":
                raise TimeoutError(DIRTY)

    w.a.hook = record
    for instant in (1500, 3499, 3500, 5499, 5500, 7499, 7500, 9500):
        db.ms = instant
        await dispatcher.dispatch_due()
    [task] = await db.tasks()
    if case == "retry":
        assert task.status == DeliveryStatus.DEAD_LETTER and task.retry_count == 3
        assert [ms - 1500 for ms in attempts] == [0, 2000, 4000, 6000]
        assert not w.a.posts and len(db.alerts) == 1
    elif case == "all_bad":
        assert (
            task.status == DeliveryStatus.DEAD_LETTER
            and not w.a.events
            and len(db.alerts) == 1
        )
    else:
        assert task.status == (
            DeliveryStatus.DEGRADED if case == "degraded" else DeliveryStatus.SUCCESS
        )
        decoded = web._decode(w.ui.receipt_key, A, task.downstream_msg_id)
        assert (decoded.chat, decoded.ids) == ("chat-a", ["msg-1"])
        assert w.a.posts == [(BODY, [b"one"] if case == "degraded" else [])]
        assert len(db.alerts) == int(case == "degraded")


async def test_dispatch_offline_order_and_resume(db, w):
    await db.configure((A, B))
    await db.ingest(message("新版 first"))
    await db.ingest(message("新版 second"), "second")
    dispatcher = db.dispatcher()
    w.a.flags.add("login")
    await dispatcher.dispatch_due()
    ids = []
    for uid in ("uid", "second"):
        tasks = {t.target_id: t for t in await db.tasks(uid)}
        assert (
            tasks["group"].status == DeliveryStatus.PENDING
            and tasks["group"].retry_count == 0
        )
        assert tasks["other"].status == DeliveryStatus.SUCCESS
        ids.append(tasks["group"].task_id)
    assert not w.a.posts and len(db.alerts) == 1
    async with db.store.transaction() as repo:
        assert (
            await repo.get_account_session_status("a") == SessionStatus.OFFLINE_ALERTED
        )
        await repo.record_session_change(
            source_id=None,
            account_id="a",
            from_status=SessionStatus.OFFLINE_ALERTED,
            to_status=SessionStatus.ONLINE,
            offline_since_ms=None,
            reason="recovered",
            created_at_ms=db.ms,
        )
    w.a.flags.clear()
    await dispatcher.dispatch_due()
    assert w.a.posts == [("新版 first", []), ("新版 second", [])]
    for uid, tid in zip(("uid", "second"), ids, strict=True):
        [task] = [t for t in await db.tasks(uid) if t.target_id == "group"]
        assert (
            task.task_id == tid
            and task.status == DeliveryStatus.SUCCESS
            and task.retry_count == 0
        )


@pytest.mark.parametrize("fault", ["partial", "missing"])
async def test_dispatch_unknown_survives_restart(db, w, fault):
    await db.configure((A, B))
    await db.ingest(message(images=(w.image(),)))
    if fault == "partial":
        w.a.flags.add("split")
        w.a.hook = fail_at("upload")
    else:
        w.a.flags.add("missing")
    await db.dispatcher().dispatch_due()
    w.a.flags.clear()
    w.a.hook = None
    await db.dispatcher().dispatch_due()
    tasks = {t.target_id: t for t in await db.tasks()}
    a = tasks["group"]
    assert a.status == DeliveryStatus.DEAD_LETTER and a.error_reason.startswith(
        "send_outcome_unknown:"
    )
    assert a.retry_count == 0 and a.downstream_msg_id is None
    assert tasks["other"].status == DeliveryStatus.SUCCESS and len(db.alerts) == 1
    assert len(w.a.posts) == len(w.pages["b"].posts) == 1


@pytest.mark.parametrize(
    "case",
    [
        "historical",
        "single_fallback",
        "multi_fallback",
        "edit_unknown",
        "partial_recall",
        "first_recall_denied",
        "last_recall_denied",
        "denied",
        "recall",
        "exit",
        "rule_removed",
    ],
)
async def test_mutation_service(db, w, case):
    partial_denial = case in ("first_recall_denied", "last_recall_denied")
    multi = partial_denial or case in ("multi_fallback", "partial_recall")
    if multi:
        w.a.flags.add("split")
    await db.ingest(message(images=(w.image(),)) if multi else message())
    dispatch = db.dispatcher()
    await dispatch.dispatch_due()
    [original] = await db.tasks()
    ids = web._decode(w.ui.receipt_key, A, original.downstream_msg_id).ids
    if case == "historical":
        await w.sender.close()
        w.sender = w.make(targets={})
    if case == "rule_removed":
        await db.configure(())
    if case == "single_fallback":
        w.a.flags.add("no-edit")
    if case == "edit_unknown":
        w.a.hook = fail_at("wait:ack/2")
    if case == "denied":
        w.a.flags.add("no-recall")
    if case == "partial_recall":
        w.a.hook = fail_at("wait:row/msg-2")
    denied_id = ids[0] if case == "first_recall_denied" else ids[-1]
    if partial_denial:
        w.a.flags.add(f"row/{denied_id}/no-recall")
    if partial_denial or case in ("recall", "denied", "partial_recall"):
        await db.recall()
    else:
        await db.edit("退出订阅" if case == "exit" else "新版修订")
    if case == "edit_unknown":
        assert (
            await db.pending()
            and not w.a.withdrawals
            and w.a.edits == [("新版修订", [])]
        )
    elif case == "partial_recall":
        assert await db.pending() and w.a.withdrawals == [ids[0]]
        db.ms += 5_000
        await db.mutations.recover_pending()
        assert await db.pending() and w.a.withdrawals == [ids[0]]
        w.a.hook = None
        db.ms += 10_000
        await db.mutations.recover_pending()
        assert not await db.pending() and w.a.withdrawals == ids
    else:
        assert not await db.pending()
    await dispatch.dispatch_due()
    await db.dispatcher().dispatch_due()
    fallback = case in ("multi_fallback", "single_fallback")
    assert len(await db.tasks()) == 1 + fallback
    assert len(w.a.posts) == len(ids) + fallback
    if fallback:
        assert w.a.posts[-1] == ("新版修订", []) and not w.a.edits
    if case == "historical":
        assert w.a.edits == [("新版修订", [])] and w.a.url.endswith("/history/chat-a")
    if case in ("exit", "recall", "rule_removed"):
        assert not w.a.edits
    expected = [] if case in ("historical", "edit_unknown", "denied") else ids
    assert w.a.withdrawals == [mid for mid in expected if not partial_denial or mid != denied_id]
    assert len(db.alerts) == int(case == "denied" or partial_denial)
    if db.alerts:
        assert "同步撤回失败" in db.alerts[0] and not w.a.edits


@pytest.mark.parametrize(
    "stage,kind", [("wait:ready", SendRetryable), ("wait:ack/1", SendOutcomeUnknown)]
)
async def test_operation_deadline(w, stage, kind):
    # Expire the same real asyncio timeout at a deterministic browser boundary.
    original = asyncio.timeout
    budgets = []

    def capture(delay):
        budget = original(delay)
        budgets.append(budget)
        return budget

    async def stall(step):
        if step == stage:
            budgets[0].reschedule(asyncio.get_running_loop().time())
            await asyncio.Future()

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(asyncio, "timeout", capture)
        w.a.hook = stall
        with pytest.raises(kind) as err:
            await w.sender.send(A, message())
    assert_safe(err)
    assert len(budgets) == 1 and len(w.a.posts) == int(kind is SendOutcomeUnknown)


async def test_shutdown_waits_for_receipt(w):
    arrived, release = asyncio.Event(), asyncio.Event()

    async def pause(step):
        if step == "wait:ack/1":
            arrived.set()
            await release.wait()

    w.a.hook = pause
    work = asyncio.create_task(w.sender.send(A, message()))
    await arrived.wait()
    closing = asyncio.create_task(w.sender.close())
    await asyncio.sleep(0)
    assert not closing.done() and "close" not in w.a.events
    with pytest.raises(SendRejected):
        await w.sender.send(B, message())
    release.set()
    receipt = await work
    await closing
    assert web._decode(w.ui.receipt_key, A, receipt).ids == ["msg-1"]
    assert w.a.events[-2:] == ["close", "stop"]


@pytest.mark.parametrize("cancel", [False, True])
async def test_after_last_remote_confirmation(w, cancel):
    async def after_ack(root):
        if w.a.posts:
            if cancel:
                raise asyncio.CancelledError
            w.a.flags.add("login")
            return 1_610_612_737
        return 0

    sender = w.make(memory_probe=SimpleNamespace(rss=after_ack))
    if cancel:
        with pytest.raises(asyncio.CancelledError):
            await sender.send(A, message())
    else:
        receipt = await sender.send(A, message())
        assert web._decode(w.ui.receipt_key, A, receipt).ids == ["msg-1"]
        assert not await sender.check_account_online("a")
    assert len(w.a.posts) == 1


async def test_driver_handshake_cancel(w, monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()
    driver = Driver(w)
    stopped = AsyncMock()

    async def handshake():
        entered.set()
        await release.wait()
        return driver

    driver.start = handshake
    driver.stop = stopped
    monkeypatch.setattr(async_api, "async_playwright", lambda: driver)
    work = asyncio.create_task(w.sender.send(A, message()))
    await entered.wait()
    work.cancel()
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await work
    stopped.assert_awaited_once()
    assert not w.a.events and w.sender._watcher is None


@pytest.mark.parametrize("action", ["edit", "recall"])
async def test_offline_mutations_are_indeterminate(w, action):
    receipt = await w.sender.send(A, message())
    w.a.flags.add("login")
    with pytest.raises(MutationOutcomeUnknown) as err:
        if action == "recall":
            await w.sender.recall(A, receipt)
        else:
            await w.sender.edit(A, receipt, message("新版"))
    assert_safe(err)
    assert not w.a.edits and not w.a.withdrawals


async def test_historical_origin_and_owned_rows(w):
    receipt = await w.sender.send(A, message())
    await w.sender.close()
    bad = w.make(
        targets={},
        ui=replace(w.ui, history_url=lambda chat: "https://other.invalid/" + chat),
    )
    count = len(w.a.events)
    with pytest.raises(MutationRejected):
        await bad.recall(A, receipt)
    assert len(w.a.events) == count
    w.a.flags.add("wrong-author")
    with pytest.raises(MutationRejected):
        await w.make(targets={}).recall(A, receipt)
    assert not w.a.withdrawals
