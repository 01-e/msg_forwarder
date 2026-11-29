"""Feishu tenant authentication, media upload and single-message customer delivery."""

import asyncio
import json
import logging
import math
import os
import re
import ssl
import stat
import threading
import time
import unicodedata
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, TypeVar
from urllib.parse import quote
from uuid import uuid4

import httpx

from fwd.domain.masking import mask_text
from fwd.domain.models import (
    ForwardTarget,
    SenderCapabilities,
    SenderType,
    SourceMessage,
)
from fwd.ports.sender_adapter import (
    MutationOutcomeUnknown,
    MutationRejected,
    SendOutcomeUnknown,
    SendRejected,
    SendRetryable,
)

_TOKEN_URL = "https://accounts.feishu.cn/oauth/v3/token"
_IM = "https://open.feishu.cn/open-apis/im/v1/"
_IMAGE_LIMIT = 10_485_760
_T = TypeVar("_T")
_MARKUP = re.compile(
    r"</?(?:at|i|u|s)(?=[\s>])|\*\*.+?\*\*|\[[^\[\]\n]+\]\([^)]+\)|\x60{3}", re.I | re.S
)
_CAPABILITIES = SenderCapabilities(
    supports_single_bubble_mixed=True,
    supports_image_upload=True,
    supports_recall=True,
    supports_inline_edit=True,
)
_COMMON_DENIED = {99991672, 99991668, 99991663}
_MESSAGE_DENIED = {
    230001,
    230002,
    230006,
    230013,
    230017,
    230018,
    230022,
    230025,
    230027,
    230028,
    230035,
    230038,
    230054,
    230055,
    232009,
}
_DENIED = {
    "token": {20002, 20009, 20048},
    "upload": _COMMON_DENIED
    | {234001, 234002, 234006, 234007, 234010, 234011, 234039, 234041},
    "create": _COMMON_DENIED
    | _MESSAGE_DENIED
    | {230015, 230019, 230029, 230034, 230036, 230053, 230075},
    "edit": _COMMON_DENIED
    | _MESSAGE_DENIED
    | {230011, 230050, 230071, 230072, 230073, 230074, 230075, 230110},
    "recall": _COMMON_DENIED
    | {230001, 230002, 230006, 230009, 230013, 230026, 230027, 230050, 230054, 232009},
}


def _control(value: str) -> bool:
    return any(unicodedata.category(c) == "Cc" for c in value)


@dataclass(frozen=True, slots=True, kw_only=True, repr=False)
class AppCredentials:
    app_id: str
    app_secret: str

    def __post_init__(self) -> None:
        if not self.app_id.strip() or _control(self.app_id) or self.app_secret == "":
            raise ValueError("invalid_app_credentials")

    def __repr__(self) -> str:
        return "AppCredentials(****)"


@dataclass(frozen=True, slots=True, kw_only=True, repr=False)
class AppBotDestination:
    receive_id: str
    receive_id_type: Literal["chat_id"] = "chat_id"

    def __post_init__(self) -> None:
        if (
            self.receive_id_type != "chat_id"
            or not self.receive_id
            or any(c.isspace() for c in self.receive_id)
            or _control(self.receive_id)
        ):
            raise ValueError("invalid_destination")

    def __repr__(self) -> str:
        return "AppBotDestination(****)"


class _Failure(Exception):
    """Transport-neutral classification, shared even by send and edit token waiters."""

    def __init__(
        self,
        stage: str,
        *,
        permanent: bool = False,
        zero: bool = False,
        code: int | None = None,
    ):
        super().__init__(mask_text(stage), *((code,) if code is not None else ()))
        self.permanent = permanent
        self.zero = zero or stage != "create"


@dataclass(slots=True)
class _Call:
    clock: Callable[[], float]
    deadline: float
    loop_deadline: float
    stage: str = "validation"
    replayed: bool = False

    def remaining(self) -> float:
        remaining = min(
            self.deadline - self.clock(),
            self.loop_deadline - asyncio.get_running_loop().time(),
        )
        if remaining <= 0:
            raise _Failure(self.stage, zero=True)
        return remaining


@dataclass(frozen=True, slots=True, repr=False)
class _Token:
    value: str
    generation: int
    refresh_at: float


@dataclass(slots=True, repr=False)
class _Refresh:
    task: asyncio.Task[_Token]
    waiters: int = 0


@dataclass(slots=True, repr=False)
class _AppState:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    cached: _Token | None = None
    generation: int = 0
    refresh: _Refresh | None = None


@contextmanager
def _private_request() -> Iterator[None]:
    owner = asyncio.current_task()

    def visible(record: logging.LogRecord) -> bool:
        try:
            return asyncio.current_task() is not owner
        except RuntimeError:
            return True

    loggers = [
        logging.getLogger(name)
        for name in (
            "httpx",
            "httpcore",
            "httpcore.connection",
            "httpcore.http11",
            "httpcore.http2",
            "httpcore.proxy",
            "httpcore.socks",
            "http.cookiejar",
        )
    ]
    for logger in loggers:
        logger.addFilter(visible)
    try:
        yield
    finally:
        for logger in loggers:
            logger.removeFilter(visible)


def _certificate_error(exc: BaseException) -> bool:
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        if isinstance(current, ssl.SSLCertVerificationError):
            return True
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return False


def _read_image(root: Path, name: str, stop: threading.Event) -> bytes:
    path = (root / name).resolve(strict=True)
    path.relative_to(root)
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= _IMAGE_LIMIT:
        raise ValueError("invalid_image")

    def open_regular(filename: str, flags: int) -> int:
        return os.open(
            filename,
            flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
        )

    with open(path, "rb", opener=open_regular) as stream:
        opened = os.fstat(stream.fileno())
        current = path.resolve(strict=True)
        current.relative_to(root)
        if not os.path.samestat(info, opened) or not os.path.samestat(
            opened, current.stat()
        ):
            raise ValueError("image_changed")
        # On the Linux deployment verify the opened handle, including renamed parents.
        if os.path.isdir("/proc/self/fd"):
            Path(f"/proc/self/fd/{stream.fileno()}").resolve(strict=True).relative_to(
                root
            )
        data = bytearray()
        while not stop.is_set():
            block = stream.read(min(64 * 1024, _IMAGE_LIMIT + 1 - len(data)))
            if not block:
                if not data or len(data) != opened.st_size:
                    raise ValueError("image_changed")
                return bytes(data)
            data.extend(block)
            if len(data) > _IMAGE_LIMIT:
                raise ValueError("image_too_large")
    return b""  # The cancelled caller discards the result.


async def _image_bytes(root: Path, path: str) -> bytes:
    stop = threading.Event()
    worker = asyncio.create_task(asyncio.to_thread(_read_image, root, path, stop))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        stop.set()
        await asyncio.gather(worker, return_exceptions=True)
        raise
    except (OSError, ValueError, RuntimeError):
        pass
    raise _Failure("read_image", permanent=True)


def _content(text: str, keys: list[str], edit: bool) -> dict[str, str]:
    if not keys and not _MARKUP.search(text):
        kind, content = "text", {"text": text}
    elif not edit and not text and len(keys) == 1:
        kind, content = "image", {"image_key": keys[0]}
    else:
        rows: list[list[dict[str, object]]] = []
        if text:
            rows.append([{"tag": "text", "text": text, "un_escape": False}])
        rows.extend([{"tag": "img", "image_key": key}] for key in keys)
        return {
            "msg_type": "post",
            "content": json.dumps({"zh_cn": {"content": rows}}, ensure_ascii=False),
        }
    return {"msg_type": kind, "content": json.dumps(content, ensure_ascii=False)}


def _message_url(receipt: str) -> str:
    if (
        not receipt
        or receipt == "."
        or ".." in receipt
        or _control(receipt)
        or any(c.isspace() or c in "/\\?#" for c in receipt)
    ):
        raise _Failure("message_id", permanent=True)
    return _IM + "messages/" + quote(receipt, safe="")


def _object(response: httpx.Response) -> dict[str, object]:
    try:
        obj = response.json()
    except (ValueError, RecursionError):
        return {}
    return obj if isinstance(obj, dict) else {}


def _check_response(stage: str, status: int, obj: dict[str, object]) -> None:
    code = obj.get("code", 0 if stage == "token" else None)
    if 200 <= status < 300 and type(code) is int and code == 0:
        return
    if status == 429:
        raise _Failure(stage, zero=True, code=status)
    if status == 408 or status >= 500 or 300 <= status < 400:
        raise _Failure(stage, code=status)
    if type(code) is int and code != 0:
        if code == 230020:
            raise _Failure(stage, zero=True, code=code)
        raise _Failure(stage, permanent=code in _DENIED[stage], code=code)
    # A non-success response carrying a success code is contradictory.
    denied = stage != "token" and status in {401, 403, 413, 415} and "code" not in obj
    raise _Failure(stage, permanent=denied, code=status)


def _required(data: object, key: str, stage: str) -> str:
    value = data.get(key) if isinstance(data, dict) else None
    if not isinstance(value, str) or not value.strip():
        raise _Failure(stage)
    return value


class FeishuAppBotSender:
    def __init__(
        self,
        *,
        accounts: Mapping[str, AppCredentials],
        targets: Mapping[tuple[str, str], AppBotDestination],
        client: httpx.AsyncClient,
        media_root: Path,
        timeout_s: float = 15.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if (
            isinstance(timeout_s, bool)
            or not math.isfinite(timeout_s)
            or timeout_s <= 0
        ):
            raise ValueError("invalid_timeout")
        self._accounts = dict(accounts)
        self._targets = dict(targets)
        secrets: dict[str, str] = {}
        for creds in self._accounts.values():
            if secrets.setdefault(creds.app_id, creds.app_secret) != creds.app_secret:
                raise ValueError("conflicting_app_credentials")
        self._states = {app_id: _AppState() for app_id in secrets}
        self._root = media_root.resolve()
        self._timeout = timeout_s
        self._clock = clock
        self._client = client

    def __repr__(self) -> str:
        return f"FeishuAppBotSender(timeout_s={self._timeout!r})"

    @property
    def capabilities(self) -> SenderCapabilities:
        return _CAPABILITIES

    async def _operation(
        self,
        target: ForwardTarget,
        action: Callable[[_Call, AppCredentials], Awaitable[_T]],
        *,
        mutation: bool,
    ) -> _T:
        call = _Call(
            self._clock,
            self._clock() + self._timeout,
            asyncio.get_running_loop().time() + self._timeout,
        )
        try:
            async with asyncio.timeout(self._timeout):
                creds = self._accounts.get(target.sender_account_id)
                if target.sender_type != SenderType.FEISHU_APP_BOT or creds is None:
                    raise _Failure("account", permanent=True)
                return await action(call, creds)
        except _Failure as exc:
            error = exc
        except Exception:
            error = _Failure(call.stage)
        if mutation:
            failure: Exception = (
                MutationRejected(*error.args)
                if error.permanent
                else MutationOutcomeUnknown(*error.args)
            )
        elif error.permanent:
            failure = SendRejected(*error.args)
        elif error.zero:
            failure = SendRetryable(*error.args)
        else:
            failure = SendOutcomeUnknown(*error.args)
        raise failure

    async def _http(
        self, call: _Call, request: httpx.Request
    ) -> tuple[int, dict[str, object]]:
        request.extensions["timeout"] = httpx.Timeout(call.remaining()).as_dict()
        try:
            with _private_request():
                response = await self._client.send(
                    request, auth=None, follow_redirects=False
                )
        except (httpx.ConnectError, ssl.SSLCertVerificationError) as exc:
            failure = _Failure(
                call.stage,
                permanent=call.stage not in {"edit", "recall"}
                and _certificate_error(exc),
                zero=True,
            )
        except (httpx.PoolTimeout, httpx.ConnectTimeout):
            failure = _Failure(call.stage, zero=True)
        else:
            return response.status_code, _object(response)
        raise failure

    async def _refresh(
        self, call: _Call, creds: AppCredentials, state: _AppState
    ) -> _Token:
        request = httpx.Request(
            "POST",
            _TOKEN_URL,
            data={
                "grant_type": "client_credentials",
                "client_id": creds.app_id,
                "client_secret": creds.app_secret,
            },
        )
        start = self._clock()
        async with asyncio.timeout(call.remaining()):
            status, obj = await self._http(call, request)
        _check_response("token", status, obj)
        value = _required(obj, "access_token", "token")
        ttl = obj.get("expires_in")
        if obj.get("token_type") != "Bearer" or type(ttl) is not int or ttl <= 0:
            raise _Failure("token")
        state.generation += 1
        token = _Token(value, state.generation, start + ttl - min(60.0, ttl / 10))
        state.cached = token
        return token

    async def _token(self, call: _Call, creds: AppCredentials) -> _Token:
        call.stage = "token"
        state = self._states[creds.app_id]
        async with state.lock:
            if state.cached is not None and self._clock() < state.cached.refresh_at:
                return state.cached
            if state.refresh is None or state.refresh.task.done():
                state.refresh = _Refresh(
                    asyncio.create_task(self._refresh(call, creds, state))
                )
            refresh = state.refresh
            refresh.waiters += 1
        try:
            return await asyncio.shield(refresh.task)
        finally:
            # No await between decrement and detach: a later waiter cannot join a cancelled flight.
            refresh.waiters -= 1
            if not refresh.waiters:
                if state.refresh is refresh:
                    state.refresh = None
                if not refresh.task.done():
                    refresh.task.cancel()
                    await asyncio.gather(refresh.task, return_exceptions=True)

    async def _authorized(
        self,
        call: _Call,
        creds: AppCredentials,
        stage: str,
        build: Callable[[], httpx.Request],
    ) -> dict[str, object]:
        state = self._states[creds.app_id]
        while True:
            token = await self._token(call, creds)
            request = build()
            request.headers["Authorization"] = f"Bearer {token.value}"
            call.stage = stage
            status, obj = await self._http(call, request)
            code = obj.get("code")
            data = obj.get("data")
            if (
                stage == "create"
                and isinstance(data, dict)
                and data.get("message_id")
                and code != 0
            ):
                raise _Failure(stage)
            if status in {200, 400, 401} and type(code) is int and code == 99991663:
                if (
                    state.cached is not None
                    and state.cached.generation == token.generation
                ):
                    state.cached = None
                if not call.replayed:
                    call.replayed = True
                    continue
            if (
                stage == "recall"
                and status in {200, 400, 404}
                and type(code) is int
                and code == 230110
            ):
                return {}
            _check_response(stage, status, obj)
            return obj

    async def _payload(
        self, call: _Call, creds: AppCredentials, message: SourceMessage, *, edit: bool
    ) -> dict[str, str]:
        if not message.raw_text and not message.image_assets:
            raise _Failure("empty_message", permanent=True)
        if any(
            i.status.strip().lower() != "ok" or not i.local_path.strip()
            for i in message.image_assets
        ):
            raise _Failure("invalid_asset", permanent=True)
        keys = []
        for image in message.image_assets:
            call.stage = "read_image"
            blob = await _image_bytes(self._root, image.local_path)

            def upload() -> httpx.Request:
                return httpx.Request(
                    "POST",
                    _IM + "images",
                    data={"image_type": "message"},
                    files={"image": ("image", blob, "application/octet-stream")},
                )

            obj = await self._authorized(call, creds, "upload", upload)
            keys.append(_required(obj.get("data"), "image_key", "upload"))
        return _content(message.raw_text, keys, edit)

    async def send(self, target: ForwardTarget, message: SourceMessage) -> str:
        async def create(call: _Call, creds: AppCredentials) -> str:
            destination = self._targets.get(
                (target.target_id, target.sender_account_id)
            )
            if destination is None:
                raise _Failure("destination", permanent=True)
            payload = await self._payload(call, creds, message, edit=False)
            payload.update(receive_id=destination.receive_id, uuid=str(uuid4()))
            obj = await self._authorized(
                call,
                creds,
                "create",
                lambda: httpx.Request(
                    "POST",
                    _IM + "messages",
                    params={"receive_id_type": destination.receive_id_type},
                    json=payload,
                ),
            )
            return _required(obj.get("data"), "message_id", "create")

        return await self._operation(target, create, mutation=False)

    async def edit(
        self, target: ForwardTarget, downstream_msg_id: str, message: SourceMessage
    ) -> None:
        async def update(call: _Call, creds: AppCredentials) -> None:
            url = _message_url(downstream_msg_id)
            payload = await self._payload(call, creds, message, edit=True)
            obj = await self._authorized(
                call, creds, "edit", lambda: httpx.Request("PUT", url, json=payload)
            )
            data = obj.get("data", {})
            if (
                not isinstance(data, dict)
                or data.get("message_id", downstream_msg_id) != downstream_msg_id
            ):
                raise _Failure("edit")

        await self._operation(target, update, mutation=True)

    async def recall(self, target: ForwardTarget, downstream_msg_id: str) -> None:
        async def delete(call: _Call, creds: AppCredentials) -> None:
            url = _message_url(downstream_msg_id)
            await self._authorized(
                call, creds, "recall", lambda: httpx.Request("DELETE", url)
            )

        await self._operation(target, delete, mutation=True)
