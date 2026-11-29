"""Host resource sampling and maintenance of the managed image cache."""

import asyncio
import ctypes
import json
import os
import re
import stat
import sys
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from typing import Protocol, cast

from fwd.adapters.db.sqlite_repos import SQLiteMaintenanceStore
from fwd.application.maintenance_service import CleanupCounts

_NAME = re.compile(r"[0-9a-f]{32}\.(?:jpg|png|webp|gif)")
_SHARD = re.compile("[0-9a-f]{2}")


class _Usage(Protocol):
    @property
    def percent(self) -> float: ...


class _Probe(Protocol):
    def virtual_memory(self) -> _Usage: ...
    def disk_usage(self, path: Path) -> _Usage: ...


def _sample(path: Path) -> tuple[float, float]:
    probe = cast(_Probe, import_module("psutil"))
    return probe.virtual_memory().percent, probe.disk_usage(path).percent


def _linked(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _directory(path: Path) -> bool:
    info = path.lstat()
    return stat.S_ISDIR(info.st_mode) and not _linked(info)


def _identity(info: os.stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino


@dataclass(frozen=True)
class _Candidate:
    parent: tuple[int, int]
    file: tuple[int, int]
    ctime_ns: int

    def matches(self, parent: os.stat_result, file: os.stat_result, cutoff_ms: int) -> bool:
        return (
            not _linked(parent) and stat.S_ISDIR(parent.st_mode) and self.parent == _identity(parent)
            and not _linked(file) and stat.S_ISREG(file.st_mode) and self.file == _identity(file)
            and file.st_ino != 0 and self.ctime_ns == file.st_ctime_ns
            and file.st_mtime_ns <= cutoff_ms * 1_000_000
        )


def _scan(root: Path, after: str, cutoff_ms: int, limit: int) -> dict[str, _Candidate]:
    if not root.exists() or not all(_directory(path) for path in (*root.parents, root)):
        return {}
    result = {}
    for shard in sorted(root.iterdir()):
        if not _SHARD.fullmatch(shard.name) or (after and shard.name < after[:2]):
            continue
        try:
            parent = shard.lstat()
            if _linked(parent) or not stat.S_ISDIR(parent.st_mode):
                continue
            files = sorted(shard.iterdir())
        except (FileNotFoundError, NotADirectoryError):
            continue
        for path in files:
            key = shard.name + "/" + path.name
            if key <= after or not path.name.startswith(shard.name) or not _NAME.fullmatch(path.name):
                continue
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            candidate = _Candidate(_identity(parent), _identity(info), info.st_ctime_ns)
            if candidate.matches(parent, info, cutoff_ms):
                result[key] = candidate
                if len(result) == limit:
                    return result
    return result


if sys.platform == "win32":
    from ctypes import wintypes

    _READ_ATTRIBUTES = 0x80
    _DELETE = 0x10000
    _SHARE_READ = 1
    _OPEN_EXISTING = 3
    _OPEN_REPARSE_POINT = 0x00200000
    _BACKUP_SEMANTICS = 0x02000000
    _FILE_DISPOSITION_INFO = 4

    @contextmanager
    def _windows_handle(path: Path, access: int, share: int) -> Iterator[int]:
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        create = kernel.CreateFileW
        create.argtypes = (
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        )
        create.restype = wintypes.HANDLE
        handle = create(str(path), access, share, None, _OPEN_EXISTING,
                        _OPEN_REPARSE_POINT | _BACKUP_SEMANTICS, None)
        if handle == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            yield handle
        finally:
            kernel.CloseHandle(wintypes.HANDLE(handle))

    def _unlink_windows(path: Path, candidate: _Candidate, cutoff: int) -> bool:
        with ExitStack() as stack:
            for parent in reversed(path.parents):
                if parent != Path(path.anchor):
                    # Deny rename/delete until all child verification and disposal finish.
                    stack.enter_context(_windows_handle(parent, _READ_ATTRIBUTES, _SHARE_READ))
                if not _directory(parent):
                    return False
            handle = stack.enter_context(_windows_handle(path, _DELETE | _READ_ATTRIBUTES, _SHARE_READ))
            if not candidate.matches(path.parent.lstat(), path.lstat(), cutoff):
                return False
            delete = ctypes.c_ubyte(1)
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            if not kernel.SetFileInformationByHandle(
                wintypes.HANDLE(handle), _FILE_DISPOSITION_INFO, ctypes.byref(delete), ctypes.sizeof(delete)
            ):
                raise ctypes.WinError(ctypes.get_last_error())
            return True


def _unlink(path: Path, candidate: _Candidate, cutoff: int) -> bool:
    try:
        if sys.platform == "win32":
            return _unlink_windows(path, candidate, cutoff)
        with ExitStack() as stack:
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            fd = os.open(path.anchor, flags)
            stack.callback(os.close, fd)
            for part in path.parts[1:-1]:
                fd = os.open(part, flags, dir_fd=fd)
                stack.callback(os.close, fd)
            info = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
            if not candidate.matches(os.fstat(fd), info, cutoff):
                return False
            os.unlink(path.name, dir_fd=fd)
            return True
    except (FileNotFoundError, NotADirectoryError):
        return False


def _references(
    root: Path, path: Path, page: list[tuple[str, str]]
) -> list[str] | None:
    matches = []
    try:
        for uid, raw in page:
            assets = json.loads(raw)
            if not isinstance(assets, list):
                return None
            found = False
            for asset in assets:
                if not isinstance(asset, dict) or any(
                    not isinstance(asset.get(field), str) for field in ("orig_url", "status", "local_path")
                ):
                    return None
                local = asset["local_path"]
                if not local:
                    if asset["status"].strip().lower() == "ok":
                        return None
                    continue
                if (root / local).resolve() == path:
                    found = True
            if found:
                matches.append(uid)
    except (ValueError, TypeError, RecursionError, RuntimeError, OSError):
        return None
    return matches


async def _remove_in_thread(path: Path, candidate: _Candidate, cutoff: int) -> bool:
    worker = asyncio.create_task(asyncio.to_thread(_unlink, path, candidate, cutoff))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        while not worker.done():
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not worker.cancelled():
            worker.exception()
        raise


class LocalMaintenanceIO:
    def __init__(
        self, store: SQLiteMaintenanceStore, *, media_root: Path, data_dir: Path,
        sample: Callable[[Path], tuple[float, float]] = _sample,
    ) -> None:
        self._store = store
        self._root = media_root.absolute()
        self._data_dir = data_dir.absolute()
        self._sample = sample
        self._after = ""
        self._candidates: dict[str, _Candidate] = {}

    async def sample_resources(self) -> tuple[float, float]:
        try:
            return await asyncio.to_thread(self._sample, self._data_dir)
        except Exception:
            pass
        raise RuntimeError("resource sampling failed")

    async def list_media_candidates(self, cutoff_ms: int, batch_size: int) -> list[str]:
        if batch_size < 1:
            raise ValueError("invalid batch size")
        try:
            page = await asyncio.to_thread(_scan, self._root, self._after, cutoff_ms, batch_size)
            if not page and self._after:
                page = await asyncio.to_thread(_scan, self._root, "", cutoff_ms, batch_size)
        except Exception:
            pass
        else:
            self._after = next(reversed(page)) if len(page) == batch_size else ""
            self._candidates = page
            return list(page)
        raise RuntimeError("media scan failed")

    async def delete_media_if_safe(self, candidate: str, cutoff_ms: int, batch_size: int) -> bool:
        expected = self._candidates.get(candidate)
        if expected is None:
            return False
        if batch_size < 1:
            raise ValueError("invalid batch size")
        path = self._root / candidate
        try:
            async with self._store.transaction() as repo:
                referenced = False
                async for page in repo.asset_pages(batch_size):
                    matches = await asyncio.to_thread(_references, self._root, path, page)
                    if matches is None:
                        return False
                    for uid in matches:
                        if not await repo.media_reference_ready(uid, cutoff_ms):
                            return False
                        referenced = True
                return referenced and await _remove_in_thread(path, expected, cutoff_ms)
        except Exception:
            pass
        raise RuntimeError("media removal failed")

    async def prune_history(self, cutoff_ms: int, batch_size: int) -> CleanupCounts:
        try:
            return await self._store.prune_history(cutoff_ms, batch_size)
        except Exception:
            pass
        raise RuntimeError("history pruning failed")

