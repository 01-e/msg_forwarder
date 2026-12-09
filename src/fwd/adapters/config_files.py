"""Atomic private file updates and cooperative process locks."""

import os
import sys
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from pathlib import Path
from stat import S_IMODE, S_ISREG
from tempfile import NamedTemporaryFile


class LockUnavailable(OSError):
    """Another process holds the requested lock."""


class FileChanged(ValueError):
    """The file changed between validation and the write lock."""


def _lock_file(descriptor: int) -> None:
    if sys.platform == "win32":
        import msvcrt

        msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)


@contextmanager
def file_lock(path: Path) -> Iterator[None]:
    if path.is_symlink():
        raise OSError("Expected a regular lock file")
    descriptor = os.open(
        path,
        os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    try:
        if not S_ISREG(os.fstat(descriptor).st_mode):
            raise OSError("Expected a regular lock file")
        try:
            _lock_file(descriptor)
        except OSError:
            raise LockUnavailable("The operation is in use") from None
        yield
    finally:
        os.close(descriptor)


def engine_lock(db: Path) -> Path:
    path = db.resolve()
    return path.with_name(path.name + ".engine.lock")


def private_bytes(path: Path, *, limit: int | None = None) -> bytes | None:
    if path.is_symlink():
        raise OSError("Expected a regular configuration file")
    if not path.exists():
        return None
    if not path.is_file():
        raise OSError("Expected a regular configuration file")
    with path.open("rb") as stream:
        data = stream.read() if limit is None else stream.read(limit + 1)
    if limit is not None and len(data) > limit:
        raise ValueError("Configuration file is too large")
    return data


def _atomic_replace(path: Path, content: bytes) -> None:
    temporary = None
    try:
        with NamedTemporaryFile(
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as stream:
            temporary = Path(stream.name)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def replace_config(
    path: Path,
    content: bytes,
    *,
    overwrite: bool = True,
    expected: tuple[bytes | None] | None = None,
) -> None:
    """Preserve the previous bytes under the same lock as the atomic replacement."""
    backup = path.with_name(path.name + ".bak")
    with file_lock(path.with_name(path.name + ".lock")):
        if backup.is_symlink() or (backup.exists() and not backup.is_file()):
            raise OSError("Expected a regular backup file")
        previous = private_bytes(path)
        if expected is not None and previous != expected[0]:
            raise FileChanged("Configuration changed after validation")
        if previous is not None:
            if not overwrite:
                raise FileExistsError("Configuration output already exists")
            if expected is not None and previous == content:
                return
            _atomic_replace(backup, previous)
        _atomic_replace(path, content)


def apply_config_files(
    updates: Sequence[tuple[Path, bytes | None, bytes]], apply: Callable[[], int]
) -> int:
    """Publish validated files, then restore them if activation fails."""
    with ExitStack() as locks:
        for path, _, _ in sorted(updates, key=lambda item: item[0]):
            locks.enter_context(file_lock(path.with_name(path.name + ".lock")))
        for path, before, _ in updates:
            if private_bytes(path) != before:
                raise FileChanged("Configuration changed after validation")
            backup = path.with_name(path.name + ".bak")
            if backup.is_symlink() or (backup.exists() and not backup.is_file()):
                raise OSError("Expected a regular backup file")
        written: list[tuple[Path, bytes | None]] = []
        try:
            for path, before, after in updates:
                if before == after and (sys.platform == "win32" or S_IMODE(path.stat().st_mode) == 0o600):
                    continue
                if before is not None:
                    _atomic_replace(path.with_name(path.name + ".bak"), before)
                _atomic_replace(path, after)
                written.append((path, before))
            return apply()
        except BaseException:
            for path, before in reversed(written):
                if before is None:
                    path.unlink()
                else:
                    _atomic_replace(path, before)
            raise
