"""Offline specification acceptance: observe external deliveries and durable facts together."""

import asyncio
import io
import json
import socket
import sys
import time
from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import asdict, replace
from datetime import datetime, timezone
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import structlog
import yaml
from PIL import Image
from playwright import async_api
from typer.testing import CliRunner

from fwd.adapters.db.connection import open_database
from fwd.adapters.db.sqlite_repos import SQLiteRepositoryStore
from fwd.adapters.senders.feishu_webhook import WebhookEndpoint
from fwd.adapters.sources import feishu_web_source as chat
from fwd.application.config_service import ConfigService
from fwd.cli import main as cli
from fwd.domain.models import MessageType, SenderType, SessionStatus, SourceType

ROOT = Path(__file__).resolve().parents[2]
START = 1_800_007_200_000
HOOK = "FEISHU_WEBHOOK"
BOT = "FEISHU_APP_BOT"
REAL = "FEISHU_REAL_ACCOUNT"
CANARY = "sentinel-credential-never-visible"


def target(name="out", kind=HOOK, account=""):
    return dict(target_id=name, sender_type=kind, sender_account_id=account)


def rule(name="r", *, customer="alpha", targets=None, **fields):
    return dict(
        rule_id=name,
        source_id="src",
        customer_id=customer,
        dispatch_mode="PARALLEL",
        targets=targets or [target()],
        **fields,
    )


def document(*rules, source_type="FEISHU_CHAT"):
    return dict(
        customers=[
            dict(customer_id=name, customer_name=name, status="ENABLED")
            for name in ("alpha", "beta")
        ],
        sources=[
            dict(
                source_id="src",
                source_type=source_type,
                target_endpoint="https://feed.invalid/live",
                own_account_ids=["self"],
                auth_profile_path="profile",
            )
        ],
        rules=list(rules or [rule()]),
    )


def message(mid, body=None, *, at=START, **fields):
    return chat.MessageSnapshot(
        **(
            dict(
                native_msg_id=str(mid),
                source_created_ms=at,
                sender_id="author",
                sender_name="Author",
                raw_text=str(mid) if body is None else body,
                msg_type=MessageType.TEXT,
            )
            | fields
        )
    )


def photo(name):
    return chat.DOMImage(url="https://feed.invalid/" + name)


def png(name):
    data = io.BytesIO()
    Image.new("RGB", (2, 2), {"first": "red", "last": "blue"}[name]).save(
        data, format="PNG"
    )
    return data.getvalue()


class PageProtocol:
    def __init__(self):
        self.rows = []
        self.queries = []
        self.edited = {}
        self.inbox = asyncio.Queue()
        self.previous = None
        self.open_chat = AsyncMock()
        self.probe = AsyncMock(return_value="ready")
        self.close = AsyncMock()

    async def observe(self, page):
        return self

    async def read_snapshot(self, page, ref):
        return self.edited[ref]

    async def history(self, page, *, start_ms, end_ms):
        self.queries.append((start_ms, end_ms))
        for row in self.rows:
            yield row

    async def poll(self):
        if self.previous is not None:
            self.previous.set()
            self.previous = None
        try:
            events, self.previous = self.inbox.get_nowait()
        except asyncio.QueueEmpty:
            return ()
        return events

    async def feed(self, *events):
        done = asyncio.Event()
        self.inbox.put_nowait((events, done))
        await asyncio.wait_for(done.wait(), 180)


class Wire:
    def __init__(self, clock):
        self.clock = clock
        self.posts = []
        self.calls = []
        self.admin = []
        self.email = []
        self.media = []
        self.uploads = []
        self.failure = {}
        self.admin_down = False
        self.mutations = []
        self.refusals = {}

    async def smtp(self, email, **kwargs):
        self.email.append(email.get_content())
        return {}, "OK"

    def http(self, req):
        path = req.url.path
        host = req.url.host
        if host == "feed.invalid":
            name = path[1:]
            self.media.append((name, self.clock()))
            if name == "bad":
                return httpx.Response(503)
            return httpx.Response(
                200, content=png(name), headers={"Content-Type": "image/png"}
            )
        if host == "admin.invalid":
            self.admin.append(json.loads(req.content)["content"]["text"])
            return httpx.Response(503 if self.admin_down else 200, json={"code": 0})
        if host == "hook.invalid":
            name = path.rsplit("/", 1)[1]
            body = json.loads(req.content)["content"]["text"]
            self.calls.append((name, body, self.clock()))
            if status := self.failure.get((name, body)):
                return httpx.Response(status, json={"msg": "token=" + CANARY})
            self.posts.append((name, body, time.monotonic()))
            return httpx.Response(200, json={"code": 0})
        assert host in {"accounts.feishu.cn", "open.feishu.cn"}, (req.method, req.url)
        if "token" in path:
            payload = dict(
                access_token="offline-only", token_type="Bearer", expires_in=7200
            )
        elif path.endswith("/images"):
            image = next(name for name in ("first", "last") if png(name) in req.content)
            self.uploads.append(image)
            payload = dict(data={"image_key": "img-" + image})
        elif req.method in ("PATCH", "PUT", "DELETE"):
            receipt = path.rsplit("/", 1)[1]
            body = json.loads(req.content) if req.content else {}
            self.mutations.append((req.method, receipt, body))
            if code := self.refusals.get(req.method):
                return httpx.Response(400, json={"code": code})
            payload = dict(data={"message_id": receipt})
        else:
            assert req.method == "POST" and path.endswith("/messages")
            body = json.loads(req.content)
            content = json.loads(body["content"])
            self.posts.append(
                (body["receive_id"], content.get("text", content), time.monotonic())
            )
            payload = dict(data={"message_id": "om_" + str(len(self.posts))})
        return httpx.Response(200, json={"code": 0, **payload})


async def pragmas(path):
    async with open_database(path) as db:
        for sql, expected in [
            ("PRAGMA journal_mode", "wal"),
            ("PRAGMA foreign_keys", 1),
            ("PRAGMA busy_timeout", 5000),
        ]:
            assert await db.execute_fetchall(sql) == [(expected,)]


class World:
    def __init__(self, root, patch):
        self.db = root / "acceptance.db"
        self.patch = patch
        self.now = START
        self.page = PageProtocol()
        self.wire = Wire(lambda: self.now)
        self.deploy = cli.Deployment(sources={SourceType.FEISHU_CHAT: self.source})
        self.env = dict(
            ADMIN_FEISHU_WEBHOOK_URL="https://admin.invalid/hook",
            ADMIN_SMTP_HOST="mail.invalid",
            ADMIN_SMTP_PORT="587",
            ADMIN_EMAIL_FROM="from@example.invalid",
            ADMIN_EMAIL_TO="to@example.invalid",
            FEISHU_APP_ID="demo",
            FEISHU_APP_SECRET=CANARY,
            FEISHU_SENDER_ACCOUNT_ID="demo_bot",
            FEISHU_RECEIPT_HMAC_KEY="offline-fixture-" * 3,
        )
        self.settings = cli.Settings(self.db, self.env, self.deploy)

    def source(self, channel, bindings):
        page = SimpleNamespace(
            url="https://feed.invalid/live",
            context=SimpleNamespace(cookies=AsyncMock(return_value=[])),
            evaluate=AsyncMock(return_value="fixture"),
        )
        session = SimpleNamespace(
            start=AsyncMock(),
            page=AsyncMock(return_value=page),
            close=AsyncMock(return_value=True),
            root_process=AsyncMock(return_value=chat.RootProcess(1, 1)),
        )
        return chat.FeishuWebSource(
            parser=self.page,
            recovery=bindings,
            media=bindings.media,
            sessions=SimpleNamespace(create=lambda path: session),
            memory=SimpleNamespace(rss=AsyncMock(return_value=100)),
            clock_ms=lambda: self.now,
            poll_interval_s=0.003,
        )

    async def rows(self, sql, args=()):
        async with open_database(self.db) as db:
            return list(await db.execute_fetchall(sql, args))

    async def tasks(self):
        return await self.rows(
            "SELECT target_id, status FROM delivery_tasks ORDER BY task_id"
        )

    async def cli(self, *args, code=0, answers=None, db=None):
        result = await asyncio.to_thread(
            CliRunner().invoke,
            cli.app,
            ["--db", str(db or self.db), *args],
            input=answers,
        )
        assert result.exit_code == code, (result.output, result.exception)
        return result.output

    def bind(self, doc):
        for source in doc["sources"]:
            if source["source_type"] == "FEISHU_CHAT":
                self.deploy.source_conversations[source["source_id"]] = source["target_endpoint"]
        for entry in doc["rules"]:
            for dest in entry["targets"]:
                name = dest["target_id"]
                kind = SenderType(dest["sender_type"])
                self.deploy.target_conversations[kind, name] = name
                if kind == SenderType.FEISHU_WEBHOOK:
                    self.deploy.webhooks[name, dest["sender_account_id"]] = WebhookEndpoint(
                        webhook_url="https://hook.invalid/hook/" + name
                    )

    async def apply(self, doc, code=0):
        doc["sources"][0]["auth_profile_path"] = str(self.db.parent / "profile")
        self.bind(doc)
        path = self.db.with_suffix(".yaml")
        path.write_text(yaml.safe_dump(doc, allow_unicode=True), encoding="utf8")
        return await self.cli("apply", "-f", str(path), code=code)

    @asynccontextmanager
    async def runtime(self, *, start=True):
        async with cli.build_runtime(self.settings) as (runtime, snapshots):
            try:
                if start:
                    await runtime.start_sources(tuple(runtime.sources))
                yield runtime, snapshots
            finally:
                await runtime.stop_sources()

    @property
    def deliveries(self):
        return [(name, body) for name, body, stamp in self.wire.posts]


@pytest.fixture
async def world(tmp_path, monkeypatch):
    def guard(original):
        def call(sock, addr):
            if isinstance(addr, tuple) and addr[0] in {"127.0.0.1", "::1"}:
                return original(sock, addr)
            pytest.fail("External connection attempted")

        return call

    for name in ("connect", "connect_ex"):
        monkeypatch.setattr(socket.socket, name, guard(getattr(socket.socket, name)))
    monkeypatch.setattr(
        async_api, "async_playwright", lambda: pytest.fail("Real browser attempted")
    )
    monkeypatch.syspath_prepend(str(ROOT / "tests" / "unit"))
    fixture = World(tmp_path, monkeypatch)
    monkeypatch.setattr(cli, "_settings", lambda db: replace(fixture.settings, db=db or fixture.db))
    monkeypatch.setattr(time, "time_ns", lambda: fixture.now * 1_000_000)
    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: client(
            **({"transport": httpx.MockTransport(fixture.wire.http)} | kw)
        ),
    )
    smtp = cli.AdminSmtpAlertAdapter
    monkeypatch.setattr(
        cli, "AdminSmtpAlertAdapter", lambda **kw: smtp(**kw, send=fixture.wire.smtp)
    )
    monkeypatch.chdir(tmp_path)
    for key, value in fixture.env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("FWD_DEPLOYMENT", raising=False)
    await pragmas(fixture.db)
    yield fixture


async def test_rules_example_original(world):
    path = ROOT / "rules.example.yaml"
    text = path.read_text(encoding="utf8")
    doc = yaml.safe_load(text)
    store = SQLiteRepositoryStore(world.db)
    assert await ConfigService(store, yaml.safe_load).apply(text) == 1
    async with store.transaction() as repo:
        assert await repo.config_version() == 1
        groups = (
            await repo.list_customers(),
            await repo.list_sources(),
            await repo.list_rules(),
        )
        assert tuple(map(len, groups)) == (2, 3, 4)
        assert {s.source_type for s in groups[1]} == set(SourceType)
        assert {t.sender_type for r in groups[2] for t in r.targets} == set(SenderType)
        for rows, section, key in zip(
            groups,
            ("customers", "sources", "rules"),
            ("customer_id", "source_id", "rule_id"),
            strict=True,
        ):
            by_id = {
                getattr(row, key): json.loads(json.dumps(asdict(row))) for row in rows
            }
            for proposal in doc[section]:
                assert {k: by_id[proposal[key]][k] for k in proposal} == proposal
    second = world.db.with_name("cli.db")
    await pragmas(second)
    world.bind(doc)

    def forbidden(*args):
        pytest.fail("Config validation must not instantiate adapters")

    world.deploy.sources[SourceType.NICHE_WEB_API] = forbidden
    world.deploy.sources[SourceType.NICHE_WEB_BROWSER] = forbidden
    world.deploy.senders[SenderType.FEISHU_REAL_ACCOUNT] = forbidden
    assert (
        await world.cli("apply", "-f", str(path), db=second)
    ).strip() == "Applied config version 1"


@pytest.mark.parametrize("boundary", [False, True])
async def test_ac01_watermark(world, boundary):
    await world.apply(document())
    async with world.runtime() as (rt, _):
        rows = (
            [message("at")]
            if boundary
            else [
                *(message(i, at=START - 50 + i) for i in range(50)),
                message("new", at=START + 5000),
            ]
        )
        await world.page.feed(*rows)
        await rt.dispatcher.dispatch_due()
        assert world.deliveries == [("out", "at" if boundary else "new")]
        assert await world.tasks() == [("out", "SUCCESS")]


def contains_instant(body, ms):
    # Accept epoch seconds/milliseconds or a timestamp with the same precision in UTC/local time.
    seconds = ms / 1000
    stamps = [datetime.fromtimestamp(seconds, tz) for tz in (timezone.utc, None)]
    return any(
        s in body
        for s in [
            str(ms),
            str(seconds) if ms % 1000 else str(ms // 1000),
            *(
                stamp.isoformat(
                    sep=sep, timespec="milliseconds" if ms % 1000 else "seconds"
                )
                for stamp in stamps
                for sep in (" ", "T")
            ),
        ]
    )


@pytest.mark.parametrize("gap", [1_800_000, 3_600_000, 3_600_001, 3_900_000])
async def test_ac02_backfill_limit(world, gap):
    await world.apply(document())
    before = message("before")
    async with world.runtime() as (rt, _):
        await world.page.feed(before)
        await rt.dispatcher.dispatch_due()
        since = START + 10_000
        await rt.bindings.state(
            "src", SessionStatus.RECONNECTING, "disconnected", since, since
        )
    world.now = since + gap
    short = gap <= 3_600_000
    count = 3 if short else 20
    rows = [message(i, at=since + i + 1) for i in range(count)]
    world.page.rows = [*reversed(rows), before]
    async with world.runtime() as (rt, _):
        await world.page.feed(*rows)
        await rt.dispatcher.dispatch_due()
        assert world.deliveries == [
            ("out", "before"),
            *([("out", str(i)) for i in range(count)] if short else []),
        ]
        assert await world.tasks() == [("out", "SUCCESS")] * (
            1 + (count if short else 0)
        )
        assert world.page.queries == ([(START, world.now)] if short else [])
        if short:
            assert not world.wire.admin
        else:
            assert len(world.wire.admin) == 1 and "未自动补发" in world.wire.admin[0]
            assert all(
                contains_instant(world.wire.admin[0], t) for t in (since, world.now)
            ), (since, world.now, world.wire.admin)


@pytest.mark.parametrize("kind", ["NICHE_WEB_API", "NICHE_WEB_BROWSER"])
async def test_ac03_distinct_occurrences_and_reobservation(world, kind):
    # Reuse synthetic site/session protocols already exercised by Tasks 24/25.
    if kind == "NICHE_WEB_API":
        protocol = import_module("test_niche_web_api")
        endpoint = protocol.Wire()
        endpoint.respond()

        def source(channel, bindings):
            return endpoint.source(
                media=bindings.media,
                sequences=bindings,
                report_state=bindings.session_changed,
            )
    else:
        protocol = import_module("test_niche_web_browser")
        endpoint = protocol.Rig(world.db.parent)

        def source(channel, bindings):
            return endpoint.source(
                media=bindings.media,
                sequences=bindings,
                report_state=bindings.session_changed,
            )

    world.deploy.sources[SourceType(kind)] = source
    await world.apply(document(source_type=kind))
    try:
        async with world.runtime() as (rt, _):
            text = replace(protocol.TEXT, raw_text="注意回撤")
            if kind == "NICHE_WEB_API":
                await protocol.get(endpoint.requests)
                await protocol.get(endpoint.requests)
                first, second = [
                    protocol.event(None, text, START + i * 2000, occurrence_key=k)
                    for i, k in enumerate(("one", "two"))
                ]
                await endpoint.feed(first, second)
                await endpoint.feed(first)
            else:
                first, second = [
                    protocol.new(snap=text, stamp=START + i * 2000, occurrence_key=k)
                    for i, k in enumerate(("one", "two"))
                ]
                await endpoint.site.consumed(first, second)
                await endpoint.site.consumed(first)
            await rt.dispatcher.dispatch_due()
            assert world.deliveries == [("out", "注意回撤")] * 2
            assert await world.rows(
                "SELECT COUNT(DISTINCT msg_uid) FROM source_messages"
            ) == [(2,)]
            assert await world.tasks() == [("out", "SUCCESS")] * 2
    finally:
        if kind == "NICHE_WEB_API":
            await endpoint.client.aclose()


async def test_ac04_format_and_silent_skip(world, capsys):
    await world.apply(document())
    async with world.runtime() as (rt, _):
        await world.page.feed(
            message("q", "原样\n正文", msg_type="QUOTE", quoted_text="旧文"),
            message("q2", "回复", msg_type="QUOTE"),
            message(
                "card",
                "",
                msg_type="CARD",
                card_title="题",
                card_summary="摘",
                card_link="demo",
            ),
            message("partial", "", msg_type="CARD", card_summary="摘要"),
            message("empty", "", msg_type="CARD"),
            message("file", msg_type="FILE"),
        )
        await rt.dispatcher.dispatch_due()
        assert world.deliveries == [
            ("out", s)
            for s in (
                "【引用消息】旧文\n\n原样\n正文",
                "【引用消息】[原消息为非文本内容]\n\n回复",
                "【题】\n摘\n原文链接：demo",
                "摘要",
            )
        ]
        assert await world.tasks() == [("out", "SUCCESS")] * 4
        captured = capsys.readouterr()
        assert all(
            s in captured.out + captured.err
            for s in ("empty_card_skipped", "attachment_skipped")
        )


@pytest.mark.parametrize(
    "case,images,body,status",
    [
        ("partial", ("first", "bad", "last"), "正文", "DEGRADED"),
        ("pure-fail", ("bad",), "", "DEAD_LETTER"),
        ("mixed-fail", ("bad",), "正文", "DEGRADED"),
        ("one-bubble", ("first", "last"), "正文", "SUCCESS"),
        ("split", ("first", "last"), "正文", "SUCCESS"),
    ],
)
async def test_ac05_media_and_bubbles(world, case, images, body, status):
    split = case == "split"
    if split:
        protocol = import_module("test_feishu_real_acct")
        browser = protocol.World(world.db.parent, world.patch)
        browser.a.flags.add("split")

        def sender(client, root, key, resources):
            adapter = browser.make(
                media_root=root, ui=replace(browser.ui, receipt_key=key)
            )
            resources.push_async_callback(adapter.close)
            return adapter

        world.deploy.senders[SenderType.FEISHU_REAL_ACCOUNT] = sender
    await world.apply(
        document(
            rule(targets=[target("group", REAL, "a") if split else target("out", BOT)])
        )
    )
    async with world.runtime() as (rt, _):

        async def media_delay(seconds):
            world.now += int(seconds * 1000)

        world.patch.setattr(rt.bindings.media, "_sleep", media_delay)
        await world.page.feed(
            message("rich", body, msg_type="RICH", images=tuple(map(photo, images)))
        )
        await rt.dispatcher.dispatch_due()
        assert [s for _, s in await world.tasks()] == [status]
        failed = [at for name, at in world.wire.media if name == "bad"]
        assert failed == (
            [START, START + 2000, START + 4000] if "bad" in images else []
        )
        assert len(world.wire.admin) == int(status != "SUCCESS")
        if split:
            assert browser.a.posts == [
                ("正文", []),
                ("", [png("first")]),
                ("", [png("last")]),
            ]
        elif case == "pure-fail":
            assert world.deliveries == []
        elif case == "mixed-fail":
            assert world.deliveries == [("out", "正文")]
        else:
            assert world.wire.uploads == ["first", "last"]
            assert world.deliveries == [
                (
                    "out",
                    {
                        "zh_cn": {
                            "content": [
                                [{"tag": "text", "text": "正文", "un_escape": False}],
                                [{"tag": "img", "image_key": "img-first"}],
                                [{"tag": "img", "image_key": "img-last"}],
                            ]
                        }
                    },
                )
            ]


async def test_ac06_speaker_and_content(world):
    await world.apply(
        document(
            rule(
                "white",
                targets=[target("white", BOT)],
                speaker_whitelist=["张三"],
                include_keywords=["BTC"],
                exclude_keywords=["广告"],
            ),
            rule(
                "black",
                targets=[target("black")],
                speaker_blacklist=["王五"],
                allow_image=False,
            ),
        )
    )
    async with world.runtime() as (rt, _):
        await world.page.feed(
            message("1", "BTC大涨", sender_id="李四"),
            message("2", "今日btc大涨", sender_id="张三"),
            message("3", "BTC广告推广", sender_id="张三"),
            message(
                "4", "", sender_id="张三", msg_type="RICH", images=(photo("first"),)
            ),
            message("5", "BTC大涨", sender_id="self"),
            message("6", "王五消息", sender_id="王五"),
            message("7", "赵六消息", sender_id="赵六"),
        )
        await rt.dispatcher.dispatch_due()
        assert [b for t, b in world.deliveries if t == "white"] == [
            "BTC广告推广",
            {"image_key": "img-first"},
        ]
        assert [b for t, b in world.deliveries if t == "black"] == [
            "BTC大涨",
            "今日btc大涨",
            "BTC广告推广",
            "赵六消息",
        ]
        assert Counter(await world.tasks()) == {
            ("white", "SUCCESS"): 2,
            ("black", "SUCCESS"): 4,
        }


@pytest.mark.parametrize("bad", ["keyword", "speaker", "self", "two", "three"])
async def test_ac07_atomic_apply(world, bad):
    doc = document(rule(targets=[target("B")]))
    doc["sources"][0]["target_endpoint"] = "A"
    await world.apply(doc)
    async with world.runtime() as (rt, _):
        snapshot = await world.rows("SELECT * FROM forward_rules")
        if bad == "keyword":
            doc["rules"][0].update(include_keywords=["BTC"], exclude_keywords=["BTC"])
            expected = "BTC"
        elif bad == "speaker":
            doc["rules"][0].update(
                speaker_whitelist=["张三"], speaker_blacklist=["张三"]
            )
            expected = "张三"
        elif bad == "self":
            doc["rules"][0]["targets"] = [target("A")]
            expected = "A -> A"
        else:
            hops = [("B", "A")] if bad == "two" else [("B", "C"), ("C", "A")]
            for origin, dest in hops:
                doc["sources"].append(
                    dict(doc["sources"][0], source_id=origin, target_endpoint=origin)
                )
                doc["rules"].append(
                    rule(origin, targets=[target(dest)]) | {"source_id": origin}
                )
            expected = "A -> B -> A" if bad == "two" else "A -> B -> C -> A"
        assert expected in await world.apply(doc, code=2)
        assert await world.rows("SELECT * FROM forward_rules") == snapshot
        async with rt.bindings.store.transaction() as repo:
            assert await repo.config_version() == 1
            assert len(await repo.list_sources()) == 1
        await world.page.feed(message("still-live"))
        await rt.dispatcher.dispatch_due()
        assert world.deliveries == [("B", "still-live")]


async def test_ac08_strip_images_only(world):
    await world.apply(
        document(
            rule(
                targets=[target("out", BOT)],
                allow_image=False,
                include_keywords=["BTC"],
            )
        )
    )
    async with world.runtime() as (rt, _):
        await world.page.feed(
            message("m", "BTC突破新高", msg_type="RICH", images=(photo("first"),))
        )
        await rt.dispatcher.dispatch_due()
        assert world.wire.media == [("first", START)]
        assert not world.wire.uploads and not world.wire.admin
        assert world.deliveries == [("out", "BTC突破新高")]
        assert await world.tasks() == [("out", "SUCCESS")]


@pytest.mark.parametrize(
    "stage,action,ability,expected,methods,alerts",
    [
        ("queued", "recall", "able", [], [], 0),
        ("queued", "edit", "able", ["BTC new"], [], 0),
        ("queued", "miss", "able", [], [], 0),
        ("missed", "edit", "able", ["BTC new"], [], 0),
        ("sent", "recall", "able", ["BTC old"], ["DELETE"], 0),
        ("sent", "recall", "unsupported", ["BTC old"], [], 1),
        ("sent", "recall", "expired", ["BTC old"], ["DELETE"], 1),
        ("sent", "edit", "able", ["BTC old"], ["PUT"], 0),
        ("sent", "edit", "no-edit", ["BTC old", "BTC new"], ["PUT", "DELETE"], 0),
        ("sent", "edit", "expired", ["BTC old", "BTC new"], ["PUT", "DELETE"], 1),
        ("sent", "edit", "unsupported", ["BTC old", "BTC new"], [], 1),
        ("sent", "miss", "able", ["BTC old"], ["DELETE"], 0),
        ("sent", "miss", "expired", ["BTC old"], ["DELETE"], 1),
        ("sent", "miss", "unsupported", ["BTC old"], [], 1),
    ],
)
async def test_ac09_source_mutations(
    world, stage, action, ability, expected, methods, alerts
):
    await world.apply(
        document(
            rule(
                include_keywords=["BTC"],
                targets=[target("out", HOOK if ability == "unsupported" else BOT)],
            )
        )
    )
    if ability in ("no-edit", "expired"):
        world.wire.refusals["PUT"] = 230054
    if ability == "expired":
        world.wire.refusals["DELETE"] = 230054
    async with world.runtime() as (rt, _):
        await world.page.feed(
            message("src-m", "outside" if stage == "missed" else "BTC old")
        )
        if stage == "sent":
            await rt.dispatcher.dispatch_due()
            assert world.deliveries == [("out", "BTC old")]
        world.now += 1
        world.page.edited["src-m"] = message(
            "src-m", "outside" if action == "miss" else "BTC new"
        )
        event = chat.Recall if action == "recall" else chat.Edit
        await world.page.feed(event("src-m", world.now))
        if methods and methods[-1] == "DELETE" and action == "edit":
            assert world.deliveries == [("out", "BTC old")]
        await rt.dispatcher.dispatch_due()
        assert world.deliveries == [("out", body) for body in expected]
        assert [(method, mid) for method, mid, _ in world.wire.mutations] == [
            (method, "om_1") for method in methods
        ]
        if "PUT" in methods:
            assert json.loads(world.wire.mutations[0][2]["content"]) == {
                "text": "BTC new"
            }
        assert len(world.wire.admin) == alerts
        assert all("撤回" in body for body in world.wire.admin)
        assert await world.rows("SELECT source_state FROM source_messages") == [
            ("RECALLED" if action == "recall" else "EDITED",)
        ]
        statuses = [status for _, status in await world.tasks()]
        assert statuses.count("SUCCESS") == len(expected)
        if stage == "queued" and not expected:
            assert statuses == ["CANCELLED"]


def disable(doc):
    doc["customers"][0]["status"] = "DISABLED"
    doc["rules"][0]["status"] = "DISABLED"


async def test_ac10_live_tenant_isolation(world):
    doc = document(
        rule(include_keywords=["BTC"]),
        rule("b", customer="beta", targets=[target("other")], include_keywords=["BTC"]),
    )
    await world.apply(doc)
    await world.cli("pause-all")
    async with world.runtime(start=False) as (rt, snapshots):
        runner = asyncio.create_task(rt.serve(snapshots))
        try:
            await world.page.feed(
                message("old", "miss"), *(message(i, f"BTC {i}") for i in range(3))
            )
            assert Counter(await world.tasks()) == {
                ("out", "PENDING"): 3,
                ("other", "PENDING"): 3,
            }
            world.now += 300_000
            disable(doc)
            doc["rules"][0]["include_keywords"] = []
            doc["sources"][0]["heartbeat_interval_sec"] = 45
            async with asyncio.timeout(5):
                await world.apply(doc)
                while rt.sources["src"][0].heartbeat_interval_sec != 45:
                    await asyncio.sleep(0.01)
            assert await world.rows(
                "SELECT COUNT(*) FROM delivery_tasks WHERE msg_uid=?", ("src:old",)
            ) == [(0,)]
            await world.cli("resume-all")
            async with asyncio.timeout(5):
                while (await world.tasks()).count(("other", "SUCCESS")) < 3:
                    await asyncio.sleep(0.02)
            assert Counter(await world.tasks()) == {
                ("out", "CANCELLED"): 3,
                ("other", "SUCCESS"): 3,
            }
            assert world.deliveries == [("other", f"BTC {i}") for i in range(3)]
        finally:
            runner.cancel()
            await asyncio.gather(runner, return_exceptions=True)


async def test_ac10_disabled_replay(world):
    doc = document()
    await world.apply(doc)
    async with world.runtime() as (rt, _):
        world.wire.failure["out", "manual"] = 403
        await world.page.feed(message("manual"))
        await rt.dispatcher.dispatch_due()
        assert await world.tasks() == [("out", "DEAD_LETTER")]
        disable(doc)
        await world.apply(doc)
        world.wire.failure.clear()
        await rt.scanner.scan_once()
        await rt.dispatcher.dispatch_due()
        args = ["replay", "--task-id", "1"]
        await world.cli(*args, code=2)
        await world.cli(*args, "--force-disabled", answers="wrong\n", code=2)
        await world.cli(*args, "--force-disabled", answers="alpha\nwrong\n", code=2)
        assert (
            await world.tasks() == [("out", "DEAD_LETTER")] and world.deliveries == []
        )
        await world.cli(
            *args, "--force-disabled", answers="alpha\nCONFIRM FORCE REPLAY\n"
        )
        assert await world.rows(
            "SELECT status,force_replay_flag FROM delivery_tasks"
        ) == [("PENDING", 1)]
        await rt.dispatcher.dispatch_due()
        assert (await world.tasks(), world.deliveries) == (
            [("out", "SUCCESS")],
            [("out", "manual")],
        )


@pytest.mark.parametrize("operation", ["reactivate", "purge-customer", "purge-rule"])
async def test_ac11_reactivation_and_purge(world, operation):
    doc = document(
        rule(),
        rule(
            "other-rule",
            customer="beta",
            include_keywords=["beta-only"],
            targets=[target("other")],
        ),
    )
    await world.apply(doc)
    async with world.runtime() as (rt, _):
        await world.page.feed(*(message(i) for i in range(5)))
        disable(doc)
        await world.apply(doc)
        assert await world.tasks() == [("out", "CANCELLED")] * 5
        async with rt.bindings.store.transaction() as repo:
            for tid in range(1, 6):
                task = await repo.get_task(tid)
                assert await repo.transition_task(
                    replace(task, status=cli.DeliveryStatus.PENDING),
                    expected_status=task.status,
                    expected_locked_at_ms=None,
                )
        await world.page.feed(
            *(message(f"off{i}", at=START + i + 1) for i in range(500)),
            message("beta-only", at=START + 501),
        )
        assert await world.rows(
            "SELECT COUNT(*) FROM source_messages WHERE native_msg_id LIKE 'off%'"
        ) == [(500,)]
        assert Counter(await world.tasks()) == {
            ("out", "PENDING"): 5,
            ("other", "PENDING"): 1,
        }
        world.now += 7 * 86_400_000
        if operation != "reactivate":
            option, key = (
                ("--customer", "alpha")
                if operation == "purge-customer"
                else ("--rule", "r")
            )
            assert (
                await world.cli("purge", option, key)
            ).strip() == "Cancelled 5 tasks"
            assert await world.rows(
                "SELECT status FROM customers WHERE customer_id='alpha'"
            ) == [("DISABLED",)]
            assert Counter(await world.tasks()) == {
                ("out", "CANCELLED"): 5,
                ("other", "PENDING"): 1,
            }
            assert await world.rows(
                "SELECT effective_start_time_ms FROM forward_rules WHERE rule_id='r'"
            ) == [(world.now,)]
        doc["customers"][0]["status"] = doc["rules"][0]["status"] = "ENABLED"
        await world.apply(doc)
        assert await world.rows(
            "SELECT effective_start_time_ms FROM forward_rules WHERE rule_id='r'"
        ) == [(world.now,)]
        assert Counter(await world.tasks()) == {
            ("out", "CANCELLED"): 5,
            ("other", "PENDING"): 1,
        }
        await world.page.feed(
            message("old-unseen", at=world.now - 1), message("fresh", at=world.now)
        )
        await rt.dispatcher.dispatch_due()
        assert sorted(world.deliveries) == [("other", "beta-only"), ("out", "fresh")]
        assert Counter(await world.tasks()) == {
            ("out", "CANCELLED"): 5,
            ("other", "SUCCESS"): 1,
            ("out", "SUCCESS"): 1,
        }


@pytest.mark.parametrize("mode", ["PARALLEL", "SERIAL_SAFE"])
async def test_ac12_five_destinations(world, mode):
    serial = mode == "SERIAL_SAFE"
    names = [f"group{i}" for i in range(5)]
    targets = [
        target(name, REAL if serial else HOOK, "a" if serial else "") for name in names
    ]
    if serial:
        protocol = import_module("test_feishu_real_acct")
        browser = protocol.World(world.db.parent, world.patch)
        clocked = []
        for name in names:
            browser.targets[name, "a"] = protocol.web.ConversationTarget(
                url=protocol.BASE + "/" + name, conversation_id="chat-a"
            )

        async def observe(action):
            if action == "click:publish":
                clocked.append((browser.a.url.rsplit("/", 1)[1], time.monotonic()))

        browser.a.hook = observe

        def sender(client, root, key, resources):
            adapter = browser.make(
                media_root=root, ui=replace(browser.ui, receipt_key=key)
            )
            resources.push_async_callback(adapter.close)
            return adapter

        world.deploy.senders[SenderType.FEISHU_REAL_ACCOUNT] = sender
    await world.apply(
        document(
            rule(targets=targets) | dict(dispatch_mode=mode, serial_interval_ms=1500)
        )
    )
    async with world.runtime() as (rt, _):
        start = time.monotonic()
        await world.page.feed(message("fanout"))
        await rt.dispatcher.dispatch_due()
        assert sorted(await world.tasks()) == [(name, "SUCCESS") for name in names]
        if serial:
            assert browser.a.posts == [("fanout", [])] * 5
            assert [name for name, at in clocked] == names
            assert all(b[1] - a[1] >= 1.5 for a, b in zip(clocked, clocked[1:]))
        else:
            assert sorted(world.deliveries) == [(name, "fanout") for name in names]
            assert max(at for _, _, at in world.wire.posts) - start <= 15


async def test_ac12_retry_and_restart(world):
    await world.apply(document())
    async with world.runtime() as (rt, _):
        await world.page.feed(message("already"))
        await rt.dispatcher.dispatch_due()
        world.wire.failure["out", "unavailable"] = 429
        await world.page.feed(message("unavailable"))
        await rt.dispatcher.dispatch_due()
        await world.page.feed(message("backlog"))
        assert await world.tasks() == [
            ("out", "SUCCESS"),
            ("out", "RETRY_WAIT"),
            ("out", "PENDING"),
        ]
    async with world.runtime() as (rt, _):
        await world.page.feed(message("already"))
        assert (await rt.scanner.scan_once()).dispatcher_woken
        for delay in (1999, 1, 1999, 1, 1999, 1):
            world.now += delay
            await rt.dispatcher.dispatch_due()
        world.now = START + 10_000
        world.wire.failure.clear()
        await rt.dispatcher.dispatch_due()
        assert [
            at - START for _, body, at in world.wire.calls if body == "unavailable"
        ] == [0, 2000, 4000, 6000]
        assert world.deliveries == [("out", "already"), ("out", "backlog")]
        assert await world.tasks() == [
            ("out", "SUCCESS"),
            ("out", "DEAD_LETTER"),
            ("out", "SUCCESS"),
        ]
        [(retries, reason, original)] = await world.rows(
            "SELECT retry_count,error_reason,raw_text FROM delivery_tasks JOIN source_messages USING(msg_uid) "
            "WHERE status='DEAD_LETTER'"
        )
        assert retries == 3 and "429" in reason and original == "unavailable"


async def test_ac12_crash_after_durable_claim(world):
    # Exit after the claim transaction commits, before a sender can publish.
    # A fresh runtime must resolve the abandoned claim from the same WAL.
    await world.apply(document())
    async with world.runtime() as (rt, _):
        await world.page.feed(message("done"))
        await rt.dispatcher.dispatch_due()
        await world.page.feed(message("claimed"))
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        """
import asyncio, os, sys
sys.path.insert(0, sys.argv[1])
from fwd.adapters.db.sqlite_repos import SQLiteRepositoryStore
async def crash():
    async with SQLiteRepositoryStore(sys.argv[2]).transaction() as repo:
        assert await repo.claim_task(2, now_ms=int(sys.argv[3]))
    os._exit(42)
asyncio.run(crash())
""",
        str(ROOT / "src"),
        str(world.db),
        str(world.now),
    )
    assert await asyncio.wait_for(child.wait(), 15) == 42
    assert await world.tasks() == [("out", "SUCCESS"), ("out", "SENDING")]
    world.now += 30_001
    async with world.runtime() as (rt, _):
        assert (await rt.scanner.scan_once()).requeued == 1
        await rt.dispatcher.dispatch_due()
        assert world.deliveries == [("out", "done"), ("out", "claimed")]
        assert await world.tasks() == [("out", "SUCCESS")] * 2


async def test_ac12_thousand_message_load(world):
    await world.apply(document())
    expected = {f"load{i}" for i in range(1000)}
    async with world.runtime() as (rt, _):
        for begin in range(0, 1000, 50):
            await world.page.feed(
                *(message(f"load{i}") for i in range(begin, begin + 50))
            )
        await rt.dispatcher.dispatch_due()
    async with world.runtime() as (rt, _):
        await world.page.feed(*(message(f"load{i}") for i in range(20)))
        await rt.scanner.scan_once()
        await rt.dispatcher.dispatch_due()
    counts = Counter(body for _, body in world.deliveries)
    assert counts.keys() <= expected and all(n == 1 for n in counts.values())
    assert len(expected - counts.keys()) / 1000 < 0.005
    assert await world.rows(
        "SELECT COUNT(*) FROM delivery_tasks WHERE status='SUCCESS'"
    ) == [(len(counts),)]


@pytest.mark.parametrize("fallback", [False, True])
async def test_ac13_storm_and_fallback(world, fallback):
    stream = io.StringIO()
    doc = document()
    # A diagnostic label is deliberately contaminated at the input to alert grouping.
    customer = "alpha token=" + CANARY
    doc["customers"][0]["customer_id"] = doc["rules"][0]["customer_id"] = customer
    await world.apply(doc)
    restore = cli.configure_logging(stream)
    try:
        async with world.runtime() as (rt, _):
            world.wire.admin_down = fallback
            structlog.get_logger().warning(
                "acceptance diagnostic",
                cookie="sid=" + CANARY,
                detail="Bearer " + CANARY,
            )
            for i in range(30):
                world.now = START + i * 1000
                body = f"reject-{i}"
                world.wire.failure["out", body] = 403
                await world.page.feed(message(i, body, at=world.now))
                await rt.dispatcher.dispatch_due()
                assert len(world.wire.admin) == 1
            assert (
                world.deliveries == []
                and await world.tasks() == [("out", "DEAD_LETTER")] * 30
            )
            world.now = START + 299_999
            await rt.bindings.alerts.flush_due()
            assert len(world.wire.admin) == 1
            world.now += 1
            await rt.bindings.alerts.flush_due()
            await rt.bindings.alerts.flush_due()
            assert len(world.wire.admin) == 2 and "共 29 条" in world.wire.admin[1]
            assert world.wire.email == (world.wire.admin if fallback else [])
            assert "****" in stream.getvalue() and all(
                "****" in text for text in world.wire.admin
            )
            errors = await world.rows("SELECT error_reason FROM delivery_tasks")
            assert all("403" in reason for (reason,) in errors)
            assert CANARY not in stream.getvalue() + repr(
                (errors, world.wire.admin, world.wire.email)
            )
    finally:
        restore()
