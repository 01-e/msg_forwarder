import ast
import asyncio
import inspect
import json
import logging
import os
import ssl
import sys
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any, BinaryIO, Self
from unittest.mock import AsyncMock
from urllib.parse import parse_qs

import httpx
import pytest

from fwd.adapters.db.connection import open_database
from fwd.adapters.db.sqlite_repos import SQLiteRepositoryStore
from fwd.adapters.senders import feishu_app_bot as bot
from fwd.adapters.senders.feishu_app_bot import (
    AppBotDestination,
    AppCredentials,
    FeishuAppBotSender,
)
from fwd.application.alert_service import AlertService
from fwd.application.dispatcher import Dispatcher
from fwd.application.ingestion_service import IngestionService
from fwd.application.mutation_service import MutationService
from fwd.domain.models import (
    Customer,
    DeliveryStatus,
    DeliveryTask,
    DispatchMode,
    EnableStatus,
    ForwardRule,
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
    MutationRejected,
    SendOutcomeUnknown,
    SendRejected,
    SendRetryable,
)
from fwd.ports.source_adapter import EditedMessage, IncomingMessage

TARGET = ForwardTarget(
    target_id="group", sender_account_id="", sender_type=SenderType.FEISHU_APP_BOT
)
BODY = '  新版😀\r\n\n"\\ token=keep-this-text  '
SECRET = " private-fixture-secret "
TOKEN = "private-fixture-bearer"
CREDS = AppCredentials(app_id="app-a", app_secret=SECRET)
DEST = AppBotDestination(receive_id="chat-a")
ID = "om_fixture"
LIMIT = 10_485_760


def message(text: str = BODY, images: tuple[ImageAsset, ...] = ()) -> SourceMessage:
    return SourceMessage(
        msg_uid="uid",
        source_id="source",
        native_msg_id="native",
        raw_text=text,
        msg_type=MessageType.TEXT
        if not images
        else (MessageType.MIXED if text else MessageType.IMAGE),
        source_created_ms=0,
        updated_at_ms=0,
        ingested_at_ms=0,
        image_assets=images,
    )


def stage(req: httpx.Request) -> str:
    if req.url.path == "/oauth/v3/token":
        return "token"
    if req.url.path.endswith("/images"):
        return "upload"
    return {"POST": "create", "PUT": "edit", "DELETE": "recall"}[req.method]


def response(code: int = 0, *, status: int = 200, **extra: object) -> httpx.Response:
    return httpx.Response(status, json={"code": code, "msg": SECRET, **extra})


class Wire:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.now = 10.0
        self.ttl = 3600
        self.requests: list[httpx.Request] = []
        self.hook: (
            Callable[[httpx.Request], Awaitable[httpx.Response | None]] | None
        ) = None
        self.client = httpx.AsyncClient(
            transport=httpx.MockTransport(self.handle),
            follow_redirects=True,
            auth=httpx.DigestAuth("fake", "fake"),
            headers={"Authorization": "must-not-forward-client-default"},
        )
        self.sender = self.make()

    def make(self, **kwargs: Any) -> FeishuAppBotSender:
        options = dict(
            accounts={"": CREDS},
            targets={("group", ""): DEST},
            media_root=self.root,
            client=self.client,
            clock=lambda: self.now,
        )
        return FeishuAppBotSender(**(options | kwargs))

    def asset(self, name: str = "image.png") -> ImageAsset:
        path = self.root / name
        path.write_bytes(name.encode())
        return ImageAsset(orig_url="unused", local_path=str(path), status=" Ok ")

    def at(self, step: str) -> list[httpx.Request]:
        return [r for r in self.requests if stage(r) == step]

    async def handle(self, req: httpx.Request) -> httpx.Response:
        self.requests.append(req)
        if self.hook:
            overridden = await self.hook(req)
            if overridden is not None:
                return overridden
        step = stage(req)
        if step == "token":
            return response(
                access_token=TOKEN + str(len(self.at(step))),
                token_type="Bearer",
                expires_in=self.ttl,
            )
        if step == "upload":
            return response(data={"image_key": "img" + str(len(self.at(step)))})
        if step == "recall":
            return response()
        return response(
            data={
                "message_id": ID if step == "create" else req.url.path.rsplit("/", 1)[1]
            }
        )


@pytest.fixture
async def wire(tmp_path: Path) -> AsyncIterator[Wire]:
    root = tmp_path / "media"
    root.mkdir()
    fixture = Wire(root)
    async with fixture.client:
        yield fixture


async def perform(
    w: Wire,
    operation: str,
    *,
    msg: SourceMessage | None = None,
    target: ForwardTarget = TARGET,
    receipt: str = ID,
) -> str | None:
    if operation == "edit":
        return await w.sender.edit(target, receipt, msg or message())
    if operation == "recall":
        return await w.sender.recall(target, receipt)
    return await w.sender.send(target, msg or message())


@pytest.mark.parametrize(
    ("text", "count", "kind"),
    [
        (BODY, 0, "text"),
        (" \n ", 0, "text"),
        ('<at user_id="all"></at>' + BODY, 0, "post"),
        ("", 1, "image"),
        ("", 3, "post"),
        (BODY, 1, "post"),
        (BODY, 2, "post"),
    ],
)
async def test_wire_payload(wire: Wire, text: str, count: int, kind: str) -> None:
    assets = tuple(wire.asset(f"file-{i}") for i in range(count))
    assert await wire.sender.send(TARGET, message(text, assets)) == ID
    assert [stage(r) for r in wire.requests] == [
        "token",
        *(["upload"] * count),
        "create",
    ]
    [auth] = wire.at("token")
    assert str(auth.url) == "https://accounts.feishu.cn/oauth/v3/token"
    assert "authorization" not in auth.headers
    assert parse_qs(auth.content.decode()) == {
        "grant_type": ["client_credentials"],
        "client_id": ["app-a"],
        "client_secret": [SECRET],
    }
    for req in wire.requests[1:]:
        assert (
            req.url.host == "open.feishu.cn"
            and req.headers["Authorization"] == "Bearer " + TOKEN + "1"
        )
        assert SECRET.encode() not in req.content
    for i, req in enumerate(wire.at("upload")):
        assert req.url.path == "/open-apis/im/v1/images"
        assert "multipart/form-data" in req.headers["Content-Type"]
        assert (
            b'name="image_type"\r\n\r\nmessage' in req.content
            and b'name="image";' in req.content
        )
        assert f"\r\n\r\nfile-{i}\r\n".encode() in req.content
    [req] = wire.at("create")
    assert (
        str(req.url)
        == "https://open.feishu.cn/open-apis/im/v1/messages?receive_id_type=chat_id"
    )
    data = json.loads(req.content)
    assert data["receive_id"] == "chat-a" and data["uuid"]
    assert data["msg_type"] == kind
    if kind == "image":
        expected = {"image_key": "img1"}
    elif kind == "text":
        expected = {"text": text}
    else:
        rows = [[{"tag": "text", "text": text, "un_escape": False}]] if text else []
        rows += [[{"tag": "img", "image_key": f"img{i + 1}"}] for i in range(count)]
        expected = {"zh_cn": {"content": rows}}
    assert json.loads(data["content"]) == expected


@pytest.mark.parametrize("app_id", ["", "  ", "a\nb", "a\x7f", "a\x80"])
def test_credential_validation(app_id: str) -> None:
    with pytest.raises(ValueError):
        AppCredentials(app_id=app_id, app_secret=SECRET)


def test_configuration(wire: Wire) -> None:
    with pytest.raises(ValueError):
        AppCredentials(app_id="id", app_secret="")
    assert AppCredentials(app_id="id", app_secret=" ").app_secret == " "
    for dest in ("", " \n", "chat a", "chat\x7f"):
        with pytest.raises(ValueError):
            AppBotDestination(receive_id=dest)
    with pytest.raises(ValueError):
        AppBotDestination(receive_id="chat", receive_id_type="open_id")
    with pytest.raises(ValueError):
        wire.make(accounts={"": CREDS, "other": replace(CREDS, app_secret="different")})
    for value in (True, False, 0, -1, float("inf"), float("nan")):
        with pytest.raises(ValueError):
            wire.make(timeout_s=value)
    assert (
        all(asdict(wire.sender.capabilities).values())
        and len(asdict(wire.sender.capabilities)) == 4
    )
    with pytest.raises(AttributeError):
        wire.sender.capabilities = wire.sender.capabilities


@pytest.mark.parametrize("op", ["send", "edit", "recall"])
async def test_account_preflight(wire: Wire, op: str) -> None:
    for target in (
        replace(TARGET, sender_account_id="other"),
        replace(TARGET, sender_type=SenderType.FEISHU_WEBHOOK),
    ):
        with pytest.raises(SendRejected if op == "send" else MutationRejected):
            await perform(wire, op, target=target)
    wire.sender = wire.make(accounts={"explicit": CREDS})
    with pytest.raises(SendRejected if op == "send" else MutationRejected):
        await perform(wire, op)
    assert not wire.requests


@pytest.mark.parametrize(
    "receipt", ["", "a b", "\x00", "/a", "b\\c", "x?y", "x#y", "..", "a..b", "."]
)
@pytest.mark.parametrize("op", ["edit", "recall"])
async def test_unsafe_receipt(wire: Wire, receipt: str, op: str) -> None:
    with pytest.raises(MutationRejected):
        await perform(wire, op, receipt=receipt)
    assert not wire.requests


async def test_routes_and_receipt_without_binding(wire: Wire) -> None:
    accounts = {"": CREDS, "b": replace(CREDS, app_id="app-b")}
    targets = {
        ("group", ""): DEST,
        ("group", "b"): AppBotDestination(receive_id="chat-b"),
    }
    wire.sender = wire.make(accounts=accounts, targets=targets)
    accounts.clear()
    targets.clear()
    for account in ("", "b"):
        await perform(wire, "send", target=replace(TARGET, sender_account_id=account))
    assert [json.loads(r.content)["receive_id"] for r in wire.at("create")] == [
        "chat-a",
        "chat-b",
    ]
    assert len({json.loads(r.content)["uuid"] for r in wire.at("create")}) == 2
    assert len({r.headers["Authorization"] for r in wire.at("create")}) == 2
    removed = replace(TARGET, target_id="removed")
    with pytest.raises(SendRejected):
        await perform(wire, "send", target=removed)
    await perform(wire, "edit", target=removed, msg=message("", (wire.asset(),)))
    await perform(wire, "recall", target=removed)
    [put] = wire.at("edit")
    body = json.loads(put.content)
    assert set(body) == {"msg_type", "content"} and body["msg_type"] == "post"
    assert json.loads(body["content"]) == {
        "zh_cn": {"content": [[{"tag": "img", "image_key": "img1"}]]}
    }
    [delete] = wire.at("recall")
    assert (
        delete.content == b""
        and str(delete.url)
        == str(put.url)
        == f"https://open.feishu.cn/open-apis/im/v1/messages/{ID}"
    )


@pytest.mark.parametrize("op", ["send", "edit"])
async def test_invalid_assets(wire: Wire, op: str) -> None:
    ok = wire.asset()
    for msg in (
        message(""),
        message(images=(ok, replace(ok, status="failed"))),
        message(images=(replace(ok, local_path=" "),)),
    ):
        with pytest.raises(SendRejected if op == "send" else MutationRejected):
            await perform(wire, op, msg=msg)
    assert not wire.requests


async def test_managed_file_bounds(wire: Wire, tmp_path: Path) -> None:
    asset = wire.asset()
    path = Path(asset.local_path)
    with path.open("wb") as f:
        f.truncate(LIMIT)
    assert await perform(wire, "send", msg=message("", (asset,))) == ID
    with path.open("ab") as f:
        f.write(b"x")
    outside = tmp_path / "private"
    outside.write_bytes(b"outside")
    empty = wire.root / "empty"
    empty.touch()
    for name in (
        str(path),
        "../private",
        str(outside),
        str(wire.root),
        str(empty),
        "missing",
    ):
        for op, exc in (("send", SendRejected), ("edit", MutationRejected)):
            with pytest.raises(exc):
                await perform(
                    wire, op, msg=message(images=(replace(asset, local_path=name),))
                )
    assert len(wire.at("upload")) == len(wire.at("create")) == 1


async def test_directory_link_escape(wire: Wire, tmp_path: Path) -> None:
    import subprocess

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "private").write_bytes(b"outside")
    link = wire.root / "link"
    if os.name == "nt":
        # Directory junctions exercise reparse-point traversal without symlink privilege.
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(outside)],
            check=True,
            capture_output=True,
        )
    else:
        link.symlink_to(outside, target_is_directory=True)
    try:
        with pytest.raises(SendRejected):
            await perform(
                wire,
                "send",
                msg=message(images=(replace(wire.asset(), local_path="link/private"),)),
            )
    finally:
        link.rmdir() if os.name == "nt" else link.unlink()
    assert not wire.requests


@pytest.mark.parametrize(("ttl", "threshold"), [(3600, 3540), (10, 9)])
async def test_refresh_from_request_start(wire: Wire, ttl: int, threshold: int) -> None:
    wire.ttl = ttl

    async def elapsed(req: httpx.Request) -> httpx.Response | None:
        if stage(req) == "token":
            wire.now += 1

    wire.hook = elapsed
    await perform(wire, "send")
    wire.now = 10 + threshold - 0.01
    await perform(wire, "send")
    wire.now = 10 + threshold
    await perform(wire, "send")
    assert len(wire.at("token")) == 2


@pytest.mark.parametrize("cancel", ["leader", "waiter", "none"])
async def test_independent_single_flight(wire: Wire, cancel: str) -> None:
    wire.sender = wire.make(
        accounts={"": CREDS, "alias": CREDS, "b": replace(CREDS, app_id="app-b")},
        targets={("group", a): DEST for a in ("", "alias", "b")},
    )
    entered, release = asyncio.Event(), asyncio.Event()

    async def block(req: httpx.Request) -> httpx.Response | None:
        if stage(req) == "token" and b"client_id=app-a" in req.content:
            entered.set()
            await release.wait()

    wire.hook = block
    leader = asyncio.create_task(perform(wire, "send"))
    await entered.wait()
    waiter = asyncio.create_task(
        perform(wire, "send", target=replace(TARGET, sender_account_id="alias"))
    )
    await asyncio.sleep(0)
    assert (
        await perform(wire, "send", target=replace(TARGET, sender_account_id="b")) == ID
    )
    if cancel != "none":
        cancelled = leader if cancel == "leader" else waiter
        cancelled.cancel("external")
        with pytest.raises(asyncio.CancelledError, match="external"):
            await cancelled
    release.set()
    for task in (leader, waiter):
        if not task.cancelled():
            assert await task == ID
    assert await perform(wire, "send") == ID
    assert len(wire.at("token")) == 2


@pytest.mark.parametrize("step", ["upload", "create", "edit", "recall"])
@pytest.mark.parametrize("status", [200, 400, 401])
async def test_auth_replay_only_rejected_step(
    wire: Wire, step: str, status: int
) -> None:
    attempt = 2 if step == "upload" else 1

    async def expire(req: httpx.Request) -> httpx.Response | None:
        if stage(req) == step and len(wire.at(step)) == attempt:
            return response(99991663, status=status)

    wire.hook = expire
    op = step if step in ("edit", "recall") else "send"
    await perform(
        wire, op, msg=message(images=(wire.asset("first"), wire.asset("second")))
    )
    assert len(wire.at("token")) == 2
    assert len(wire.at("upload")) == {"upload": 3, "recall": 0}.get(step, 2)
    failed, replay = wire.at(step)[attempt - 1 : attempt + 1]
    assert failed.headers["Authorization"] != replay.headers["Authorization"]
    if step == "upload":
        assert all(b"\r\n\r\nsecond\r\n" in r.content for r in (failed, replay))
    else:
        assert failed.content == replay.content and failed.url == replay.url


async def test_shared_replay_budget(wire: Wire) -> None:
    async def reject(req: httpx.Request) -> httpx.Response | None:
        if stage(req) == "create" or (
            stage(req) == "upload" and len(wire.at("upload")) == 1
        ):
            return response(99991663, status=401)

    wire.hook = reject
    with pytest.raises(SendRejected):
        await perform(wire, "send", msg=message(images=(wire.asset(),)))
    assert [stage(r) for r in wire.requests] == [
        "token",
        "upload",
        "token",
        "upload",
        "create",
    ]


async def test_late_rejection_reuses_new_generation(wire: Wire) -> None:
    entered, release = asyncio.Event(), asyncio.Event()

    async def delayed(req: httpx.Request) -> httpx.Response | None:
        if stage(req) == "create" and req.headers["Authorization"].endswith(
            TOKEN + "1"
        ):
            if len(wire.at("create")) == 1:
                entered.set()
                await release.wait()
            return response(99991663, status=400)

    wire.hook = delayed
    old = asyncio.create_task(perform(wire, "send"))
    await entered.wait()
    assert await perform(wire, "send") == ID
    release.set()
    assert await old == ID
    assert len(wire.at("token")) == 2 and len(wire.at("create")) == 4


@pytest.mark.parametrize(
    ("step", "op", "status", "body", "failure"),
    [
        *(
            ("token", op, 400, {"code": code}, error)
            for op, error in (
                ("send", SendRejected),
                ("edit", MutationRejected),
                ("recall", MutationRejected),
            )
            for code in (20002, 20009, 20048)
        ),
        *(("token", "send", status, {}, SendRetryable) for status in (429, 503, 302)),
        ("token", "edit", 200, {}, MutationOutcomeUnknown),
        *(
            (
                "token",
                "send",
                200,
                dict(access_token=TOKEN, token_type="Bearer", expires_in=10) | bad,
                SendRetryable,
            )
            for bad in (
                {"access_token": " "},
                {"code": False},
                {"code": "0"},
                {"token_type": "bearer"},
                {"expires_in": False},
                {"expires_in": 0},
                {"expires_in": 1.5},
            )
        ),
        *(
            ("upload", op, 400, {"code": code}, error)
            for op, error in (("send", SendRejected), ("edit", MutationRejected))
            for code in (234011, 234006, 99991672)
        ),
        *(
            ("upload", op, status, obj, error)
            for op, error in (("send", SendRetryable), ("edit", MutationOutcomeUnknown))
            for status, obj in (
                (429, {}),
                (503, {}),
                (200, {"code": False}),
                (200, {"code": 0, "data": {"image_key": " "}}),
            )
        ),
        *(
            ("create", "send", 400, {"code": code}, SendRejected)
            for code in (230002, 230027, 230034, 232009, 230025, 99991672, 99991668)
        ),
        *(
            ("create", "send", s, c, e)
            for s, c, e in (
                (401, {}, SendRejected),
                (429, {}, SendRetryable),
                (400, {"code": 230020}, SendRetryable),
                (400, {"code": 230049}, SendOutcomeUnknown),
                (400, {"code": 545454}, SendOutcomeUnknown),
                (302, {}, SendOutcomeUnknown),
                (408, {}, SendOutcomeUnknown),
                (503, {"code": 99991663}, SendOutcomeUnknown),
                (200, {"code": "99991663"}, SendOutcomeUnknown),
                (200, {"code": False, "data": {"message_id": ID}}, SendOutcomeUnknown),
                (
                    401,
                    {"code": 99991663, "data": {"message_id": ID}},
                    SendOutcomeUnknown,
                ),
                (200, {"code": 0}, SendOutcomeUnknown),
                (200, {"code": 0, "data": {"message_id": "  "}}, SendOutcomeUnknown),
            )
        ),
        *(
            ("edit", "edit", 400, {"code": c}, MutationRejected)
            for c in (230054, 230071, 230072, 230075, 230011, 230110)
        ),
        *(
            ("edit", "edit", s, b, MutationOutcomeUnknown)
            for s, b in (
                (400, {"code": 230020}),
                (502, {}),
                (200, {"code": 0, "data": {"message_id": "another"}}),
                (200, {"code": 0, "data": []}),
                (200, {"code": "0"}),
                (200, {"code": 999}),
            )
        ),
        *(
            ("recall", "recall", 400, {"code": c}, MutationRejected)
            for c in (230009, 230026, 230054)
        ),
        *(
            ("recall", "recall", s, b, MutationOutcomeUnknown)
            for s, b in (
                (404, {}),
                (429, {}),
                (500, {"code": 230110}),
                (200, {"code": 999}),
                (200, {"code": False}),
            )
        ),
    ],
)
async def test_stage_receipts(
    wire: Wire,
    step: str,
    op: str,
    status: int,
    body: dict[str, object],
    failure: type[Exception],
) -> None:
    async def bad(req: httpx.Request) -> httpx.Response | None:
        if stage(req) == step:
            return httpx.Response(
                status,
                json={"msg": SECRET, **body},
                headers={"Location": "https://external.invalid"},
            )

    wire.hook = bad
    with pytest.raises(failure) as caught:
        await perform(
            wire,
            op,
            msg=message(images=(wire.asset(),)) if step == "upload" else message(),
        )
    assert caught.value.__context__ is caught.value.__cause__ is None
    assert SECRET not in repr(caught.value) and len(wire.at(step)) == 1
    assert len(wire.at("token")) == 1
    assert all(r.url.host != "external.invalid" for r in wire.requests)


@pytest.mark.parametrize(
    ("step", "op", "fault", "failure"),
    [
        *(
            ("token", op, httpx.ReadTimeout, error)
            for op, error in (("send", SendRetryable), ("edit", MutationOutcomeUnknown))
        ),
        *(
            ("token", op, ssl.SSLCertVerificationError, error)
            for op, error in (("send", SendRejected), ("recall", MutationRejected))
        ),
        ("upload", "send", httpx.ReadError, SendRetryable),
        ("upload", "edit", httpx.WriteTimeout, MutationOutcomeUnknown),
        *(
            ("create", "send", err, SendRetryable)
            for err in (httpx.PoolTimeout, httpx.ConnectTimeout, httpx.ConnectError)
        ),
        ("create", "send", ssl.SSLCertVerificationError, SendRejected),
        *(
            ("create", "send", err, SendOutcomeUnknown)
            for err in (
                httpx.ReadTimeout,
                httpx.WriteTimeout,
                httpx.RemoteProtocolError,
                httpx.WriteError,
                httpx.ReadError,
            )
        ),
        ("edit", "edit", httpx.ConnectTimeout, MutationOutcomeUnknown),
        ("recall", "recall", httpx.ReadError, MutationOutcomeUnknown),
    ],
)
async def test_network_and_exception_privacy(
    wire: Wire,
    step: str,
    op: str,
    fault: type[Exception],
    failure: type[Exception],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)

    async def fail(req: httpx.Request) -> httpx.Response | None:
        if stage(req) == step:
            wire.now += 7200
            leak = f"{SECRET}/{TOKEN}/{BODY}"
            logging.getLogger("httpcore.http11").debug("trace %s", leak)
            if fault is ssl.SSLCertVerificationError:
                try:
                    raise fault(leak)
                except ssl.SSLCertVerificationError as cert:
                    raise httpx.ConnectError(leak) from cert
            raise fault(leak)

    wire.hook = fail
    with pytest.raises(failure) as caught:
        await perform(
            wire,
            op,
            msg=message(images=(wire.asset(),)) if step == "upload" else message(),
        )
    assert caught.value.__context__ is caught.value.__cause__ is None
    visible = (
        repr(caught.value) + caplog.text + repr(wire.sender) + repr(CREDS) + repr(DEST)
    )
    assert all(s not in visible for s in (SECRET, TOKEN, BODY, DEST.receive_id))
    assert len(wire.at(step)) == 1 and len(wire.at("token")) == 1


@pytest.mark.parametrize(
    ("step", "op", "failure"),
    [
        ("token", "send", SendRetryable),
        ("upload", "send", SendRetryable),
        ("create", "send", SendOutcomeUnknown),
        ("edit", "edit", MutationOutcomeUnknown),
        ("recall", "recall", MutationOutcomeUnknown),
    ],
)
async def test_total_deadline(
    wire: Wire,
    step: str,
    op: str,
    failure: type[Exception],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Move the public deadline onto the current loop turn only after the target stage starts.
    original = asyncio.timeout
    scopes = []

    def capture(delay: float) -> asyncio.Timeout:
        scope = original(delay)
        scopes.append(scope)
        return scope

    monkeypatch.setattr(asyncio, "timeout", capture)

    async def stall(req: httpx.Request) -> httpx.Response | None:
        if stage(req) == step:
            scopes[0].reschedule(asyncio.get_running_loop().time())
            await asyncio.Future()

    wire.hook = stall
    with pytest.raises(failure) as caught:
        await perform(
            wire,
            op,
            msg=message(images=(wire.asset(),)) if step == "upload" else message(),
        )
    assert caught.value.__context__ is caught.value.__cause__ is None
    assert len(wire.at(step)) == 1


async def test_remaining_budget_and_optional_fields(wire: Wire) -> None:
    async def slow(req: httpx.Request) -> httpx.Response | None:
        if stage(req) == "token":
            wire.now += 5
            return httpx.Response(
                200,
                json={"access_token": TOKEN, "token_type": "Bearer", "expires_in": 100},
            )
        if stage(req) == "upload":
            wire.now += 4
        if stage(req) == "edit":
            return response()
        if stage(req) == "recall":
            return response(230110, status=400)

    wire.hook = slow
    await perform(wire, "edit", msg=message(images=(wire.asset(),)))
    budgets = [r.extensions["timeout"]["read"] for r in wire.requests]
    assert 14 < budgets[0] <= 15 and budgets[1:] == [10, 6]
    await perform(wire, "recall")


async def test_read_cancellation_closes_file(
    wire: Wire, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_open = open
    entered = asyncio.Event()
    loop = asyncio.get_running_loop()
    handles = []
    original_read = bot._read_image
    import threading

    local = threading.local()

    def capture_stop(root: Path, name: str, stop: threading.Event) -> bytes:
        local.stop = stop
        return original_read(root, name, stop)

    class SlowFile:
        def __init__(self, stream: BinaryIO) -> None:
            self.stream = stream

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *args: object) -> None:
            self.stream.close()

        def fileno(self) -> int:
            return self.stream.fileno()

        def read(self, size: int) -> bytes:
            loop.call_soon_threadsafe(entered.set)
            assert local.stop.wait(3)
            return self.stream.read(size)

    def controlled_open(*args: Any, **kwargs: Any) -> SlowFile:
        stream = real_open(*args, **kwargs)
        handles.append(stream)
        return SlowFile(stream)

    monkeypatch.setattr(bot, "open", controlled_open, raising=False)
    monkeypatch.setattr(bot, "_read_image", capture_stop)
    task = asyncio.create_task(
        perform(wire, "send", msg=message(images=(wire.asset(),)))
    )
    await entered.wait()
    task.cancel("read")
    with pytest.raises(asyncio.CancelledError, match="read"):
        await task
    assert handles[0].closed and not wire.requests


async def test_request_cancel_and_concurrent_logs(
    wire: Wire, caplog: pytest.LogCaptureFixture
) -> None:
    entered = asyncio.Event()
    logger = logging.getLogger("httpcore.connection")
    caplog.set_level(logging.DEBUG)
    before = logger.level, tuple(logger.filters)

    async def stall(req: httpx.Request) -> httpx.Response | None:
        if stage(req) == "create":
            logger.info(TOKEN)
            entered.set()
            await asyncio.Future()

    wire.hook = stall
    task = asyncio.create_task(perform(wire, "send"))
    await entered.wait()
    logger.info("unrelated request")
    task.cancel("request")
    with pytest.raises(asyncio.CancelledError, match="request"):
        await task
    assert (logger.level, tuple(logger.filters)) == before
    assert "unrelated request" in caplog.text and TOKEN not in caplog.text
    assert len(wire.at("create")) == 1


def test_import_boundary() -> None:
    source = inspect.getsource(bot)
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            modules = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0 and node.module
            modules = [node.module]
        else:
            continue
        for module in modules:
            assert (
                module.split(".")[0] in sys.stdlib_module_names
                or module == "httpx"
                or module.startswith("fwd.domain.")
                or module == "fwd.ports.sender_adapter"
            )
    assert all(
        marker not in source
        for marker in ("ADMIN_", "forward_rules", "sqlite", "getenv(")
    )


class Scenario:
    def __init__(self, wire: Wire, path: Path) -> None:
        self.wire = wire
        self.store = SQLiteRepositoryStore(path)
        self.ms = 0
        self.alerts: list[str] = []
        self.wire.sender = self.wire.make(
            targets={
                ("group", ""): DEST,
                ("other", ""): AppBotDestination(receive_id="second"),
            }
        )
        self.alert_service = AlertService(
            self.store, primary=self, fallback=AsyncMock(), clock_ms=lambda: self.ms
        )
        self.mutations = MutationService(
            self.store,
            resolve_sender=lambda _: wire.sender,
            alerts=self.alert_service,
            clock_ms=lambda: self.ms,
        )

    async def send_alert(self, *, redacted_text: str) -> None:
        self.alerts.append(redacted_text)

    def dispatcher(self) -> Dispatcher:
        return Dispatcher(
            self.store,
            resolve_sender=lambda _: self.wire.sender,
            alerts=self.alert_service,
            clock_ms=lambda: self.ms,
            monotonic=lambda: self.ms / 1000,
        )

    async def ingest(self, msg: SourceMessage, second: bool = False) -> None:
        targets = (TARGET, replace(TARGET, target_id="other")) if second else (TARGET,)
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
                    target_endpoint="source",
                )
            )
            await repo.save_rule(
                ForwardRule(
                    rule_id="r",
                    source_id="s",
                    customer_id="c",
                    targets=targets,
                    dispatch_mode=DispatchMode.PARALLEL,
                    effective_start_time_ms=0,
                    rule_updated_at_ms=0,
                    include_keywords=("新版",),
                )
            )
        intake = IngestionService(
            self.store, record_skip=pytest.fail, clock_ms=lambda: self.ms
        )
        await intake.on_message(
            IncomingMessage(
                source_id="s",
                msg_uid="uid",
                native_msg_id="native",
                source_created_ms=0,
                msg_type=msg.msg_type,
                raw_text=msg.raw_text,
                image_assets=msg.image_assets,
                sender_id="author",
            )
        )

    async def tasks(self) -> Sequence[DeliveryTask]:
        async with self.store.transaction() as repo:
            return await repo.tasks_for_message("uid")

    async def pending(self) -> bool:
        async with self.store.transaction() as repo:
            [sync] = await repo.list_target_syncs("uid")
            return sync.pending

    async def edit(self, text: str = "新版修订") -> None:
        await self.mutations.on_edit(
            EditedMessage(
                source_id="s",
                native_msg_id="native",
                updated_at_ms=1,
                sender_id="author",
                sender_name="",
                msg_type=MessageType.TEXT,
                raw_text=text,
                image_assets=(),
            )
        )

    async def recall(self) -> None:
        await self.mutations.on_recall(
            source_id="s", native_msg_id="native", updated_at_ms=1
        )


@pytest.fixture
async def scenario(wire: Wire, tmp_path: Path) -> AsyncIterator[Scenario]:
    from tempfile import TemporaryDirectory

    with TemporaryDirectory(dir=tmp_path) as directory:
        path = Path(directory) / "task22.db"
        async with open_database(path) as db:
            assert await db.execute_fetchall("PRAGMA journal_mode") == [("wal",)]
            assert await db.execute_fetchall("PRAGMA foreign_keys") == [(1,)]
        yield Scenario(wire, path)
    assert not path.parent.exists()


@pytest.mark.parametrize(
    "case", ["success", "degraded", "no_images", "upload_timeout", "rate_limit"]
)
async def test_dispatch_delivery(scenario: Scenario, case: str) -> None:
    wire = scenario.wire
    asset = wire.asset()
    bad = replace(asset, status="failed", local_path="")
    msg = {
        "degraded": message(images=(bad, asset)),
        "no_images": message("", (bad,)),
        "upload_timeout": message(images=(asset,)),
    }.get(case, message())
    times = []

    async def fail(req: httpx.Request) -> httpx.Response | None:
        if (
            stage(req) == "upload"
            and case == "upload_timeout"
            and len(wire.at("upload")) == 1
        ):
            raise httpx.ReadTimeout(SECRET)
        if stage(req) == "create":
            times.append(scenario.ms)
            if case == "rate_limit":
                return response(230020, status=400)

    wire.hook = fail
    await scenario.ingest(msg)
    dispatcher = scenario.dispatcher()
    await dispatcher.dispatch_due()
    if case == "upload_timeout":
        [task] = await scenario.tasks()
        assert task.status == DeliveryStatus.RETRY_WAIT and not wire.at("create")
    for ms in (1999, 2000, 3999, 4000, 5999, 6000, 8000):
        scenario.ms = ms
        await dispatcher.dispatch_due()
    [task] = await scenario.tasks()
    if case == "no_images":
        assert task.status == DeliveryStatus.DEAD_LETTER and not wire.requests
    elif case == "rate_limit":
        assert task.status == DeliveryStatus.DEAD_LETTER and times == [
            0,
            2000,
            4000,
            6000,
        ]
    else:
        assert task.status == (
            DeliveryStatus.DEGRADED if case == "degraded" else DeliveryStatus.SUCCESS
        )
        assert task.downstream_msg_id == ID and len(times) == 1
        if case == "degraded":
            assert len(scenario.alerts) == 1 and len(wire.at("upload")) == 1
            post = json.loads(json.loads(wire.at("create")[0].content)["content"])
            assert post["zh_cn"]["content"] == [
                [{"tag": "text", "text": BODY, "un_escape": False}],
                [{"tag": "img", "image_key": "img1"}],
            ]


@pytest.mark.parametrize("fault", ["read_timeout", "missing_id"])
async def test_dispatch_uncertain_restart(scenario: Scenario, fault: str) -> None:
    wire = scenario.wire

    async def received(req: httpx.Request) -> httpx.Response | None:
        if stage(req) == "create" and json.loads(req.content)["receive_id"] == "chat-a":
            if fault == "read_timeout":
                raise httpx.ReadTimeout(SECRET)
            return response(data={})

    wire.hook = received
    await scenario.ingest(message(), second=True)
    dispatcher = scenario.dispatcher()
    await dispatcher.dispatch_due()
    await dispatcher.dispatch_due()
    scenario.ms = 60_000
    await scenario.dispatcher().dispatch_due()
    tasks = {task.target_id: task for task in await scenario.tasks()}
    assert tasks["group"].status == DeliveryStatus.DEAD_LETTER
    assert tasks["group"].error_reason.startswith("send_outcome_unknown:")
    assert tasks["other"].status == DeliveryStatus.SUCCESS and len(scenario.alerts) == 1
    assert Counter(json.loads(r.content)["receive_id"] for r in wire.at("create")) == {
        "chat-a": 1,
        "second": 1,
    }


@pytest.mark.parametrize(
    "case",
    [
        "edit",
        "fallback",
        "edit_unknown",
        "recall_unknown",
        "recall_denied",
        "exit",
        "rule_removed",
    ],
)
async def test_mutation_persisted_effects(scenario: Scenario, case: str) -> None:
    wire = scenario.wire
    await scenario.ingest(
        message("", (wire.asset(),)) if case == "fallback" else message()
    )
    dispatcher = scenario.dispatcher()
    await dispatcher.dispatch_due()
    [old] = await scenario.tasks()
    assert old.status == DeliveryStatus.SUCCESS and old.downstream_msg_id == ID
    if case == "rule_removed":
        async with scenario.store.transaction() as repo:
            rule = await repo.get_rule("r")
            await repo.save_rule(replace(rule, targets=()))
    # Change only the sender's current create bindings. Historical receipts still work.
    if case != "fallback":
        wire.sender = wire.make(targets={})

    async def result(req: httpx.Request) -> httpx.Response | None:
        step = stage(req)
        if case == "fallback" and step == "edit":
            return response(230072, status=400)
        if case == "edit_unknown" and step == "edit":
            return response(data={"message_id": "unrelated"})
        if case == "recall_unknown" and step == "recall":
            if len(wire.at("recall")) == 1:
                raise httpx.ReadTimeout(SECRET)
            return response(230110, status=400)
        if case == "recall_denied" and step == "recall":
            return response(230009, status=400)

    wire.hook = result
    if case.startswith("recall"):
        await scenario.recall()
    else:
        await scenario.edit("退出订阅" if case == "exit" else "新版修订")
    if case == "edit_unknown":
        assert await scenario.pending()
        assert len(wire.at("edit")) == 1 and not wire.at("recall")
    else:
        if case == "recall_unknown":
            assert await scenario.pending() and not scenario.alerts
            scenario.ms += 5_000
        await scenario.mutations.recover_pending()
        assert not await scenario.pending()
    if case == "fallback":
        assert [t.status for t in await scenario.tasks()] == [
            DeliveryStatus.SUCCESS,
            DeliveryStatus.PENDING,
        ]
        await scenario.edit()
        assert len(wire.at("recall")) == len(wire.at("edit")) == 1
    await dispatcher.dispatch_due()
    await scenario.dispatcher().dispatch_due()
    expected_edit = int(case in ("edit", "fallback", "edit_unknown"))
    assert len(wire.at("edit")) == expected_edit
    assert len(wire.at("recall")) == {
        "recall_unknown": 2,
        "recall_denied": 1,
        "fallback": 1,
        "exit": 1,
        "rule_removed": 1,
    }.get(case, 0)
    for req in wire.at("edit") + wire.at("recall"):
        assert req.url.path == f"/open-apis/im/v1/messages/{ID}"
        assert req.headers["Authorization"].startswith("Bearer " + TOKEN)
    assert (
        len(wire.at("create"))
        == len(await scenario.tasks())
        == (2 if case == "fallback" else 1)
    )
    if case == "fallback":
        assert json.loads(wire.at("create")[0].content)["msg_type"] == "image"
        assert json.loads(json.loads(wire.at("create")[1].content)["content"]) == {
            "text": "新版修订"
        }
    assert len(scenario.alerts) == int(case == "recall_denied")
    if scenario.alerts:
        assert (
            "同步撤回失败" in scenario.alerts[0]
            and "同步撤回失败" in (await scenario.tasks())[0].error_reason
        )


async def test_token_waiter_timeout(
    wire: Wire, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_timeout = asyncio.timeout
    scopes = {}

    def record_timeout(delay: float) -> asyncio.Timeout:
        scope = real_timeout(delay)
        scopes[asyncio.current_task()] = scope
        return scope

    monkeypatch.setattr(asyncio, "timeout", record_timeout)
    entered, release = asyncio.Event(), asyncio.Event()

    async def block(req: httpx.Request) -> httpx.Response | None:
        if stage(req) == "token":
            entered.set()
            await release.wait()

    wire.hook = block
    leader = asyncio.create_task(perform(wire, "send"))
    await entered.wait()
    waiter = asyncio.create_task(perform(wire, "send"))
    await asyncio.sleep(0)
    scopes[waiter].reschedule(asyncio.get_running_loop().time())
    with pytest.raises(SendRetryable) as caught:
        await waiter
    assert caught.value.args == ("token",) and caught.value.__context__ is None
    release.set()
    assert await leader == ID
    assert len(wire.at("token")) == len(wire.at("create")) == 1


async def test_shared_refresh_failure_and_recovery(wire: Wire) -> None:
    entered, release = asyncio.Event(), asyncio.Event()

    async def block(req: httpx.Request) -> httpx.Response | None:
        if stage(req) == "token":
            entered.set()
            await release.wait()
            return httpx.Response(503)

    wire.hook = block
    first = asyncio.create_task(perform(wire, "send"))
    await entered.wait()
    second = asyncio.create_task(perform(wire, "edit"))
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(SendRetryable):
        await first
    with pytest.raises(MutationOutcomeUnknown):
        await second
    assert len(wire.requests) == 1
    wire.hook = None
    assert await perform(wire, "send") == ID


async def test_sole_refresh_owner_cancellation(wire: Wire) -> None:
    entered, closed = asyncio.Event(), asyncio.Event()

    async def block(req: httpx.Request) -> httpx.Response | None:
        if stage(req) == "token":
            entered.set()
            try:
                await asyncio.Future()
            finally:
                closed.set()

    wire.hook = block
    first = asyncio.create_task(perform(wire, "send"))
    await entered.wait()
    first.cancel("owner")
    with pytest.raises(asyncio.CancelledError, match="owner"):
        await first
    assert closed.is_set() and not wire.at("create")
    wire.hook = None
    assert await perform(wire, "send") == ID
