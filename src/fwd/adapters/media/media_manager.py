"""Fetch, validate and atomically publish one source image before ingestion."""

import asyncio
import hashlib
import io
import logging
import math
import os
import re
import threading
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlsplit
from uuid import uuid4

import httpx
import structlog
from PIL import Image, ImageOps

from fwd.domain.masking import mask_text
from fwd.domain.models import ImageAsset

_LOG = structlog.get_logger(__name__)
_EXT = {"JPEG": "jpg", "PNG": "png", "WEBP": "webp", "GIF": "gif"}
_SECRET_KEY = re.compile(
    r"signature|(?:^|[-_])(?:sig|sign|key|se|sp|sv|policy)(?:$|[-_])|token|auth|expires|credential|secret|password|api.?key",
    re.I,
)
Provider = Callable[[], Awaitable[bytes]]


@dataclass(frozen=True, slots=True, kw_only=True)
class MediaLimits:
    connect_timeout: float = 5.0
    read_timeout: float = 10.0
    fetch_timeout: float = 90.0
    max_input_bytes: int = 32 * 1024**2
    compress_above: int = 10 * 1024**2
    target_bytes: int = 9 * 1024**2
    max_frame_pixels: int = 24_000_000
    max_animation_pixels: int = 48_000_000
    retries: int = 2
    retry_interval: float = 2.0
    concurrency: int = 2
    compression_rounds: int = 8

    def __post_init__(self) -> None:
        if (
            min(
                self.max_input_bytes,
                self.compress_above,
                self.target_bytes,
                self.max_frame_pixels,
                self.max_animation_pixels,
                self.concurrency,
                self.compression_rounds,
            )
            <= 0
            or self.retries < 0
        ):
            raise ValueError("invalid media budget")
        if any(
            not math.isfinite(v) or v <= 0
            for v in (self.connect_timeout, self.read_timeout, self.fetch_timeout)
        ):
            raise ValueError("invalid acquisition timeout")
        if not math.isfinite(self.retry_interval) or self.retry_interval < 0:
            raise ValueError("invalid retry interval")


class _LocalFailure(Exception):
    """Refetching the source cannot fix this failure."""


class _BadSource(Exception):
    def __init__(self, stage: str, status: int | None = None) -> None:
        self.stage = stage
        self.status = status


def _origin(url: str) -> str:
    try:
        parsed = urlsplit(url)
        if (
            parsed.scheme in ("http", "https")
            and parsed.hostname
            and parsed.username is None
            and not parsed.fragment
            and not any(ord(c) < 32 for c in url)
            and mask_text(url) == url
            and mask_text(unquote(url)) == unquote(url)
            and not any(
                _SECRET_KEY.search(key)
                for key, _ in parse_qsl(parsed.query, keep_blank_values=True)
            )
        ):
            return url
    except ValueError:
        pass
    return (
        "opaque:sha256:"
        + hashlib.sha256(url.encode("utf-8", "surrogatepass")).hexdigest()
    )


@contextmanager
def _private_http_logs() -> Iterator[None]:
    # HTTPX logs the full URL at INFO and httpcore can log response headers at DEBUG.
    # Suppress the wire diagnostics only in this call's context, including concurrent requests.
    active = ContextVar("media_http_diagnostics", default=False)
    token = active.set(True)

    def visible(record: logging.LogRecord) -> bool:
        return not active.get()

    loggers = [
        logging.getLogger(name)
        for name in (
            "httpx",
            "http.cookiejar",
            "httpcore.connection",
            "httpcore.http11",
            "httpcore.http2",
            "httpcore.proxy",
            "httpcore.socks",
        )
    ]
    for logger in loggers:
        logger.addFilter(visible)
    try:
        yield
    finally:
        active.reset(token)
        for logger in loggers:
            logger.removeFilter(visible)


def _check_cancel(stop: threading.Event) -> None:
    if stop.is_set():
        raise _LocalFailure("cancelled")


def _check_gif(data: bytes, limits: MediaLimits) -> None:
    # Pillow accepts EOF in place of a GIF trailer. Walk length-prefixed blocks
    # so a semicolon inside compressed data (or padding after a GIF) is unambiguous.
    width = int.from_bytes(data[6:8], "little")
    height = int.from_bytes(data[8:10], "little")

    def palette_bytes(flags: int) -> int:
        return 3 * (2 << (flags & 7)) if flags & 128 else 0

    pos = 13 + palette_bytes(data[10])
    pixels = frames = 0
    while pos < len(data):
        kind = data[pos]
        pos += 1
        if kind == 0x3B and frames:
            return
        if kind == 0x21:  # Extension label, then data sub-blocks.
            pos += 1
        elif kind == 0x2C:  # Image descriptor, optional palette, LZW code size.
            left, top, w, h = (
                int.from_bytes(data[i : i + 2], "little")
                for i in range(pos, pos + 8, 2)
            )
            width, height = max(width, left + w), max(height, top + h)
            area = width * height
            pixels += area
            frames += 1
            if area > limits.max_frame_pixels or (
                frames > 1 and pixels > limits.max_animation_pixels
            ):
                raise _LocalFailure("pixel budget")
            pos += 10 + palette_bytes(data[pos + 8])
        else:
            break
        while pos < len(data) and data[pos]:
            pos += data[pos] + 1
        pos += 1
    raise _BadSource("truncated")


def _check_webp(data: bytes, maximum: int) -> None:
    # The WebP plugin constructs a native canvas during Image.open().
    kind = data[12:16]
    if len(data) < 30 or int.from_bytes(data[4:8], "little") + 8 > len(data):
        raise _BadSource("truncated")
    if kind == b"VP8X":
        w, h = (1 + int.from_bytes(data[i : i + 3], "little") for i in (24, 27))
    elif kind == b"VP8 ":
        w, h = (int.from_bytes(data[i : i + 2], "little") & 0x3FFF for i in (26, 28))
    elif kind == b"VP8L":
        bits = int.from_bytes(data[21:25], "little")
        w, h = 1 + (bits & 0x3FFF), 1 + ((bits >> 14) & 0x3FFF)
    else:
        raise _BadSource("decode")
    if w * h > maximum:
        raise _LocalFailure("pixel budget")


def _encode(
    frames: list[Image.Image],
    durations: list[float],
    loop: int | None,
    fmt: str,
    default_image: bool,
    limits: MediaLimits,
    stop: threading.Event,
) -> tuple[bytes, str]:
    animated = len(frames) > 1
    if not animated:
        fmt = "PNG" if frames[0].mode == "RGBA" else "JPEG"
    width, height = frames[0].size
    quality_steps = (88, 80, 72, 65)
    for i in range(limits.compression_rounds):
        _check_cancel(stop)
        size = (max(1, round(width * 0.8**i)), max(1, round(height * 0.8**i)))
        images = [
            frame.resize(size, Image.Resampling.LANCZOS)
            if frame.size != size
            else frame
            for frame in frames
        ]
        quality = quality_steps[min(i, len(quality_steps) - 1)]
        with io.BytesIO() as output:
            try:
                if animated:
                    options = {} if loop is None else {"loop": loop}
                    if fmt == "GIF":
                        # Each decoded frame already contains the composed canvas.
                        options["disposal"] = 2
                    images[0].save(
                        output,
                        fmt,
                        save_all=True,
                        append_images=images[1:],
                        duration=durations[1:] if default_image else durations,
                        default_image=default_image,
                        quality=quality,
                        **options,
                    )
                else:
                    images[0].save(output, fmt, quality=quality)
                if output.tell() <= limits.target_bytes:
                    if animated:
                        output.seek(0)
                        with Image.open(output) as encoded:
                            if getattr(encoded, "n_frames", 1) != len(frames):
                                raise _LocalFailure("animation frames merged")
                    return output.getvalue(), _EXT[fmt]
            except (ValueError, OSError) as exc:
                raise _LocalFailure("encoding") from exc
    raise _LocalFailure("compression budget")


def _prepare(
    data: bytes, limits: MediaLimits, stop: threading.Event
) -> tuple[bytes, str]:
    reencode = len(data) > limits.compress_above
    try:
        if data.startswith((b"GIF87a", b"GIF89a")):
            _check_gif(data, limits)
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            _check_webp(data, limits.max_frame_pixels)
        with io.BytesIO(data) as stream, Image.open(stream) as header:
            fmt = header.format
            if fmt not in _EXT or fmt is None:
                raise _LocalFailure("unsupported format")
            if header.width * header.height > limits.max_frame_pixels:
                raise _LocalFailure("pixel budget")
            header.verify()
            if fmt == "PNG":
                # verify() stops immediately after the IEND chunk type.
                stream.seek(-8, io.SEEK_CUR)
                if stream.read(12) != b"\x00\x00\x00\x00IEND\xaeB\x60\x82":
                    raise _BadSource("truncated")
        with Image.open(io.BytesIO(data), formats=[fmt]) as image:
            frames: list[Image.Image] = []
            durations: list[float] = []
            loop = image.info.get("loop")
            default_image = bool(image.info.get("default_image"))
            animated = getattr(image, "is_animated", False)
            pixels = 0
            index = 0
            while True:
                _check_cancel(stop)
                try:
                    image.seek(index)
                except EOFError:
                    break
                area = image.width * image.height
                pixels += area
                if area > limits.max_frame_pixels or (
                    animated and pixels > limits.max_animation_pixels
                ):
                    raise _LocalFailure("pixel budget")
                image.load()
                if reencode:
                    frame = image if animated else ImageOps.exif_transpose(image)
                    alpha = animated or frame.has_transparency_data
                    frames.append(frame.convert("RGBA" if alpha else "RGB"))
                    frames[-1].info.clear()
                    durations.append(image.info.get("duration", 0))
                index += 1
    except Image.DecompressionBombError as exc:
        raise _LocalFailure("pixel budget") from exc
    except (_LocalFailure, _BadSource):
        raise
    except Exception as exc:
        raise _BadSource("decode") from exc
    if reencode:
        return _encode(frames, durations, loop, fmt, default_image, limits, stop)
    return data, _EXT[fmt]


def _publish(
    root: Path, data: bytes, limits: MediaLimits, stop: threading.Event
) -> Path:
    payload, extension = _prepare(data, limits, stop)
    _check_cancel(stop)
    asset_id = uuid4().hex
    folder = root / asset_id[:2]
    if folder.resolve() != folder:
        raise _LocalFailure("cache directory")
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if folder.resolve() != folder:
        raise _LocalFailure("cache directory")
    target = folder / f"{asset_id}.{extension}"
    part = target.with_suffix(".part")
    handle = part.open("xb")
    try:
        with handle:
            handle.write(payload)
        _check_cancel(stop)
        if folder.resolve() != folder:
            raise _LocalFailure("cache directory")
        os.replace(part, target)
    except BaseException:
        part.unlink(missing_ok=True)
        raise
    return target


class MediaManager:
    def __init__(
        self,
        *,
        cache_dir: Path,
        client: httpx.AsyncClient,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        limits: MediaLimits = MediaLimits(),
    ) -> None:
        self._root = cache_dir.resolve()
        self._client = client
        self._sleep = sleep
        self._limits = limits
        self._slots = asyncio.Semaphore(limits.concurrency)

    async def fetch_http(
        self,
        url: str,
        *,
        referer: str | None = None,
        cookie: str | None = None,
        user_agent: str | None = None,
    ) -> ImageAsset:
        headers = {"Accept-Encoding": "identity"}
        headers.update(
            {
                k: v
                for k, v in (
                    ("Referer", referer),
                    ("Cookie", cookie),
                    ("User-Agent", user_agent),
                )
                if v
            }
        )

        async def get() -> bytes:
            timeout = httpx.Timeout(
                self._limits.read_timeout, connect=self._limits.connect_timeout
            )
            request = httpx.Request(
                "GET", url, headers=headers, extensions={"timeout": timeout.as_dict()}
            )
            with _private_http_logs():
                response = await self._client.send(
                    request, stream=True, follow_redirects=False, auth=None
                )
                try:
                    if not response.is_success:
                        raise _BadSource("http", response.status_code)
                    maximum = self._limits.max_input_bytes
                    length = response.headers.get("content-length", "")
                    if length.isdecimal() and int(length) > maximum:
                        raise _LocalFailure("input budget")
                    if (
                        response.headers.get("content-encoding", "identity").lower()
                        != "identity"
                    ):
                        raise _BadSource("content encoding")
                    if response.is_stream_consumed:
                        return response.content
                    data = bytearray()
                    async for chunk in response.aiter_raw():
                        if len(data) + len(chunk) > maximum:
                            raise _LocalFailure("input budget")
                        data.extend(chunk)
                    return bytes(data)
                finally:
                    await response.aclose()

        return await self._asset(url, get)

    async def from_browser(
        self, *, orig_url: str, data: bytes | Provider
    ) -> ImageAsset:
        return await self._asset(orig_url, data)

    async def _asset(self, url: str, source: bytes | Provider) -> ImageAsset:
        origin = _origin(url)
        attempts = 1 if isinstance(source, bytes) else self._limits.retries + 1
        for attempt in range(1, attempts + 1):
            status = None
            try:
                async with self._slots:
                    if isinstance(source, bytes):
                        data = source
                    else:
                        try:
                            async with asyncio.timeout(self._limits.fetch_timeout):
                                data = await source()
                        except (_LocalFailure, _BadSource):
                            raise
                        except Exception as exc:
                            raise _BadSource("fetch") from exc
                    if len(data) > self._limits.max_input_bytes:
                        raise _LocalFailure("input budget")
                    path = await self._cache(data)
                return ImageAsset(orig_url=origin, local_path=str(path), status="ok")
            except _BadSource as exc:
                stage, status = exc.stage, exc.status
                retry = attempt < attempts
            except Exception as exc:
                stage = (
                    str(exc) if isinstance(exc, _LocalFailure) else "local processing"
                )
                retry = False
            _LOG.warning(
                mask_text(
                    f"media stage={stage} status={status} attempt={attempt} origin={origin}"
                )
            )
            if not retry:
                break
            await self._sleep(self._limits.retry_interval)
        return ImageAsset(orig_url=origin, local_path="", status="failed")

    async def _cache(self, data: bytes) -> Path:
        stop = threading.Event()
        worker = asyncio.create_task(
            asyncio.to_thread(_publish, self._root, data, self._limits, stop)
        )
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            stop.set()
            # The OS rename might already be in flight. Join even after a second cancellation.
            while not worker.done():
                try:
                    await asyncio.shield(worker)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if not worker.cancelled() and worker.exception() is None:
                worker.result().unlink(missing_ok=True)
            raise
