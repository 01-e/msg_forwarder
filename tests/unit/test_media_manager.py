import asyncio
import hashlib
import io
import logging
import os
import random
import threading
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
import pytest
from PIL import Image
from structlog.testing import capture_logs

from fwd.adapters.media import media_manager as media
from fwd.adapters.media.media_manager import MediaLimits, MediaManager
from fwd.domain.models import ImageAsset

URL = "https://source.example/images/a.png"
TRIGGER = 10_485_760
TARGET = 9_437_184


def picture(fmt="PNG", *, mode="RGB", size=(48, 24), **options):
    with io.BytesIO() as buf:
        Image.new(mode, size, (12, 44, 80, 97) if mode == "RGBA" else "red").save(
            buf, fmt, **options
        )
        return buf.getvalue()


def animation():
    buf = io.BytesIO()
    frames = [Image.new("RGB", (18, 10), c) for c in ("red", "green", "blue")]
    frames[0].save(
        buf,
        "GIF",
        save_all=True,
        append_images=frames[1:],
        duration=[30, 60, 90],
        loop=3,
    )
    return buf.getvalue()


class Lab:
    def __init__(self, root):
        self.root = root
        self.requests = []
        self.waits = []
        self.reply = lambda req: httpx.Response(
            200, content=picture(), headers={"Content-Type": "application/octet-stream"}
        )

        def handler(request):
            self.requests.append(request)
            return self.reply(request)

        self.client = httpx.AsyncClient(
            transport=httpx.MockTransport(handler), follow_redirects=True
        )

    async def sleep(self, seconds):
        self.waits.append(seconds)

    def manager(self, **limits):
        return MediaManager(
            cache_dir=self.root,
            client=self.client,
            sleep=self.sleep,
            limits=replace(MediaLimits(), **limits),
        )

    def files(self):
        return [p for p in self.root.rglob("*") if p.is_file()]


@pytest.fixture
async def lab(tmp_path):
    with TemporaryDirectory(dir=tmp_path) as d:
        lab = Lab(Path(d))
        try:
            yield lab
        finally:
            await lab.client.aclose()
        assert not list(lab.root.rglob("*.part"))
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "failure", [403, 404, 429, 503, "timeout", "connect", "empty", "html", "truncated"]
)
async def test_refetchable_failures_exhaust_exact_budget(lab, failure):
    def reply(req):
        if isinstance(failure, int):
            return httpx.Response(failure)
        if failure == "timeout":
            raise httpx.ReadTimeout("read failed")
        if failure == "connect":
            raise httpx.ConnectError("connect failed")
        data = {
            "empty": b"",
            "html": b"<html>login</html>",
            "truncated": picture()[:-1],
        }
        return httpx.Response(
            200, headers={"content-type": "image/png"}, content=data[failure]
        )

    lab.reply = reply
    assert await lab.manager().fetch_http(URL) == ImageAsset(
        orig_url=URL, local_path="", status="failed"
    )
    assert len(lab.requests) == 3 and lab.waits == [2.0, 2.0]
    assert not lab.files()


async def test_second_http_attempt_succeeds_with_request_scoped_headers(lab):
    lab.reply = lambda req: (
        httpx.Response(403)
        if len(lab.requests) == 1
        else httpx.Response(
            200, content=picture(), headers={"content-type": "application/octet-stream"}
        )
    )
    manager = lab.manager()
    result = await manager.fetch_http(
        URL, referer="https://source.example/", cookie="sid=private", user_agent="UA"
    )
    assert (
        result.status == "ok"
        and result.orig_url == URL
        and Path(result.local_path).is_absolute()
    )
    assert Path(result.local_path).read_bytes() == picture()
    assert len(lab.requests) == 2 and lab.waits == [2.0]
    for req in lab.requests:
        assert (
            req.headers["Referer"],
            req.headers["Cookie"],
            req.headers["User-Agent"],
        ) == ("https://source.example/", "sid=private", "UA")
        assert (
            req.extensions["timeout"]["connect"] == 5
            and req.extensions["timeout"]["read"] == 10
        )
    await manager.fetch_http(URL)
    assert {"referer", "cookie", "user-agent"}.isdisjoint(lab.requests[-1].headers)


async def test_redirect_is_never_followed_or_logged_with_credentials(lab, caplog):
    caplog.set_level(logging.DEBUG)
    url = URL + "?X-Amz-Signature=super-secret"
    lab.reply = lambda req: httpx.Response(
        302, headers={"Location": "https://other.example/stolen"}
    )
    with capture_logs() as logs:
        asset = await lab.manager().fetch_http(
            url,
            referer="https://private.example/private-path",
            cookie="sid=private-cookie",
            user_agent="private-agent",
        )
    assert [str(req.url) for req in lab.requests] == [url] * 3 and lab.waits == [
        2.0
    ] * 2
    assert asset.orig_url == "opaque:sha256:" + hashlib.sha256(url.encode()).hexdigest()
    assert len(logs) == 3 and "302" in str(logs)
    diagnostics = str(logs) + caplog.text + repr(asset)
    for secret in ("super-secret", "private-path", "private-cookie", "private-agent"):
        assert secret not in diagnostics


@pytest.mark.parametrize("first", ["raises", "corrupt"])
async def test_browser_callback_reacquires_without_http(lab, first):
    count = 0

    async def acquire():
        nonlocal count
        count += 1
        if count == 1:
            if first == "raises":
                raise RuntimeError("private credential")
            return picture()[:24]
        return picture()

    result = await lab.manager().from_browser(orig_url=URL, data=acquire)
    assert (
        result.status == "ok" and count == 2 and lab.waits == [2.0] and not lab.requests
    )


async def test_fixed_browser_assets_preserve_dispatcher_order(lab):
    manager = lab.manager()
    payloads = [picture("JPEG"), b"invalid", picture("WEBP")]
    assets = [await manager.from_browser(orig_url=URL, data=data) for data in payloads]
    assert [asset.status for asset in assets] == ["ok", "failed", "ok"]
    assert assets[1].local_path == "" and not lab.requests and not lab.waits
    available = [
        Path(a.local_path)
        for a in assets
        if a.status.strip().lower() == "ok" and a.local_path
    ]
    assert [p.read_bytes() for p in available] == [payloads[0], payloads[2]]


@pytest.mark.parametrize("extra", [0, 1])
async def test_exact_binary_threshold_and_aspect_ratio(lab, extra):
    raw = picture("JPEG").ljust(TRIGGER + extra, b"\0")
    result = await lab.manager().from_browser(orig_url=URL, data=raw)
    assert result.status == "ok"
    path = Path(result.local_path)
    if extra:
        assert path.stat().st_size <= TARGET
    else:
        assert path.read_bytes() == raw
    with Image.open(path) as out:
        out.load()
        assert out.width == 2 * out.height


async def test_reencode_applies_exif_orientation_once(lab):
    exif = Image.Exif()
    exif[274] = 6
    raw = picture("JPEG", exif=exif).ljust(TRIGGER + 1, b"\0")
    result = await lab.manager().from_browser(orig_url=URL, data=raw)
    with Image.open(result.local_path) as out:
        assert out.size == (24, 48) and out.getexif().get(274, 1) == 1


async def test_large_transparent_png_retains_alpha(lab):
    raw = picture(mode="RGBA").ljust(TRIGGER + 1, b"\0")
    result = await lab.manager().from_browser(orig_url=URL, data=raw)
    assert Path(result.local_path).stat().st_size <= TARGET
    with Image.open(result.local_path) as out:
        assert out.getpixel((0, 0)) == (12, 44, 80, 97)


async def test_gif_keeps_frames_durations_and_loop(lab):
    raw = animation().ljust(TRIGGER + 1, b"\0")
    result = await lab.manager().from_browser(orig_url=URL, data=raw)
    assert Path(result.local_path).stat().st_size <= TARGET
    with Image.open(result.local_path) as out, Image.open(io.BytesIO(raw)) as original:
        assert out.n_frames == 3 and out.info["loop"] == 3
        for i, duration in enumerate((30, 60, 90)):
            out.seek(i)
            original.seek(i)
            assert out.info["duration"] == duration
            assert out.convert("RGB").getpixel((0, 0)) == original.convert(
                "RGB"
            ).getpixel((0, 0))


class Chunks(httpx.AsyncByteStream):
    async def __aiter__(self):
        chunk = b"x" * (1024**2)
        for _ in range(33):
            yield chunk


@pytest.mark.parametrize("declared", [False, True])
async def test_http_input_cap_is_enforced_without_refetch(lab, declared):
    lab.reply = lambda req: httpx.Response(
        200,
        stream=Chunks(),
        headers={"content-length": str(32 * 1024**2 + 1)} if declared else {},
    )
    result = await lab.manager().fetch_http(URL)
    assert result.status == "failed" and len(lab.requests) == 1
    assert not lab.waits and not lab.files()


@pytest.mark.parametrize(
    "kind", ["oversize", "pixels", "animation", "unsupported", "compression"]
)
async def test_local_limits_are_terminal_even_for_refetchable_sources(lab, kind):
    raw = picture()
    limits = {}
    if kind == "oversize":
        raw = b"x" * (32 * 1024**2 + 1)
    elif kind == "pixels":
        limits = {"max_frame_pixels": 100}
    elif kind == "animation":
        raw = animation()
        limits = {"max_animation_pixels": 360}
    elif kind == "unsupported":
        raw = picture("BMP")
    else:
        limits = {"compress_above": 1, "target_bytes": 1}
    tries = 0

    async def acquire():
        nonlocal tries
        tries += 1
        return raw

    result = await lab.manager(**limits).from_browser(orig_url=URL, data=acquire)
    assert result.status == "failed" and not result.local_path and tries == 1
    assert not lab.files() and not lab.waits


@pytest.mark.parametrize(
    "url",
    [
        "data:image/png;base64,PRIVATE",
        "blob:https://host/PRIVATE",
        "https://user:PRIVATE@host/i",
        "https://host/private?sig=PRIVATE",
        "https://host/private?credential=PRIVATE",
        "https://host/i?expires=PRIVATE",
        "https://host/private?X-Goog-Signature=PRIVATE",
        "https://host/i?token=PRIVATE",
        "https://host/i?%73ign=PRIVATE",
    ],
)
async def test_private_origin_is_stable_and_absent_from_paths_and_logs(lab, url):
    manager = lab.manager()
    with capture_logs() as logs:
        bad = await manager.from_browser(orig_url=url, data=b"")
        good = await manager.from_browser(orig_url=url, data=picture())
    assert (
        bad.orig_url
        == good.orig_url
        == "opaque:sha256:" + hashlib.sha256(url.encode()).hexdigest()
    )
    assert "PRIVATE" not in repr((bad, good, logs))
    assert len(logs) == 1


async def test_concurrent_same_source_creates_independent_managed_assets(lab):
    manager = lab.manager()
    results = await asyncio.gather(
        *(manager.fetch_http(URL + "/../../escape") for _ in range(6))
    )
    paths = [Path(r.local_path) for r in results]
    assert len(set(paths)) == len(lab.files()) == 6
    for path in paths:
        assert path == path.resolve() and path.parent.parent == lab.root
        assert path.name.startswith(path.parent.name) and len(path.parent.name) == 2
        assert path.suffix == ".png" and path.read_bytes() == picture()


async def test_atomic_rename_failure_leaves_no_asset(lab, monkeypatch):
    def fail(part, target):
        assert (
            part.suffix == ".part"
            and part.read_bytes() == picture()
            and not target.exists()
        )
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", fail)
    result = await lab.manager().fetch_http(URL)
    assert (
        result.status == "failed"
        and not lab.files()
        and not lab.waits
        and len(lab.requests) == 1
    )


@pytest.mark.parametrize("during_rename", [False, True])
async def test_cancel_joins_worker_and_removes_racing_publication(
    lab, monkeypatch, during_rename
):
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    resume = threading.Event()

    @contextmanager
    def paused():
        loop.call_soon_threadsafe(entered.set)
        assert resume.wait(5)
        yield

    if during_rename:
        original = media.os.replace

        def rename(part, target):
            with paused():
                original(part, target)

        monkeypatch.setattr(media.os, "replace", rename)
    else:
        prepare = media._prepare

        def encode(data, limits, stop):
            with paused():
                return prepare(data, limits, stop)

        monkeypatch.setattr(media, "_prepare", encode)
    task = asyncio.create_task(lab.manager().fetch_http(URL))
    try:
        async with asyncio.timeout(5):
            await entered.wait()
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
    finally:
        resume.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not lab.files() and not lab.waits


async def test_cancel_browser_acquisition_never_retries(lab):
    async def cancelled():
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await lab.manager().from_browser(orig_url=URL, data=cancelled)
    assert not lab.files() and not lab.waits


async def test_unpadded_large_png_is_compressed_and_decodable(lab):
    size = (2200, 1600)
    image = Image.frombytes(
        "RGB", size, random.Random(27).randbytes(3 * size[0] * size[1])
    )
    with io.BytesIO() as source:
        image.save(source, "PNG", compress_level=0)
        assert source.tell() > TRIGGER
        result = await lab.manager().from_browser(orig_url=URL, data=source.getvalue())
    assert 0 < Path(result.local_path).stat().st_size <= TARGET
    with Image.open(result.local_path) as decoded:
        decoded.load()
        assert decoded.width * size[1] == decoded.height * size[0]


async def test_missing_gif_trailer_is_refetched(lab):
    lab.reply = lambda req: httpx.Response(200, content=animation()[:-1])
    assert (await lab.manager().fetch_http(URL)).status == "failed"
    assert lab.waits == [2.0, 2.0] and not lab.files()


async def test_acquisition_deadline_cancels_and_closes_each_attempt(lab):
    attempts = []

    async def stalled():
        try:
            await asyncio.Event().wait()
        finally:
            attempts.append("closed")

    async with asyncio.timeout(2):
        asset = await lab.manager(fetch_timeout=1e-9).from_browser(
            orig_url=URL, data=stalled
        )
    assert asset.status == "failed" and attempts == ["closed"] * 3
    assert lab.waits == [2.0, 2.0] and not lab.files()


async def test_default_processing_concurrency_is_two(lab):
    manager = lab.manager()
    both = asyncio.Event()
    release = asyncio.Event()
    live = peak = 0

    async def acquire():
        nonlocal live, peak
        live += 1
        peak = max(peak, live)
        if live == 2:
            both.set()
        try:
            await release.wait()
            return picture()
        finally:
            live -= 1

    async with asyncio.timeout(2):
        async with asyncio.TaskGroup() as group:
            jobs = [
                group.create_task(manager.from_browser(orig_url=URL, data=acquire))
                for _ in range(5)
            ]
            await both.wait()
            release.set()
    assert peak == 2 and all(job.result().status == "ok" for job in jobs)
