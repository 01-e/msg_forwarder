"""Coordinate a reset over the private Docker runtime socket."""

import asyncio
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path

from fwd.application.config_service import ConfigError
from fwd.cli.feishu_chats import profile_busy

ROOT = Path("/srv/fwd_runtime")
_SOCKET = ".fwd-reset.sock"
_DIRECTORIES = ("config", "data", "logs", "profiles")
_REQUEST = b"reset\n"


def container_runtime() -> bool:
    return (
        sys.platform.startswith("linux")
        and os.environ.get("FWD_CONSOLE_RESTART_MODE") == "docker"
        and Path.cwd() == ROOT / "config"
    )


class RuntimeReset:
    def __init__(self) -> None:
        self.requested: asyncio.Future[tuple[asyncio.StreamReader, asyncio.StreamWriter]] = (
            asyncio.get_running_loop().create_future()
        )
        self.drained = False

    async def _receive(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        accepted = False
        try:
            async with asyncio.timeout(2):
                request = await reader.readexactly(len(_REQUEST))
            if request == _REQUEST and not self.requested.done():
                self.requested.set_result((reader, writer))
                accepted = True
        except (OSError, TimeoutError, asyncio.IncompleteReadError):
            pass
        finally:
            if not accepted:
                writer.close()

    @asynccontextmanager
    async def listen(self) -> AsyncIterator[None]:
        if sys.platform == "win32":
            raise ConfigError("Runtime reset requires Linux")
        path = ROOT / _SOCKET
        try:
            existing = path.lstat()
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISSOCK(existing.st_mode) or existing.st_uid != os.getuid():
                raise ConfigError("Unexpected reset socket path")
            try:
                _, writer = await asyncio.open_unix_connection(str(path))
            except ConnectionRefusedError:
                path.unlink()
            else:
                writer.close()
                await writer.wait_closed()
                raise ConfigError("A reset coordinator is already active")
        server = await asyncio.start_unix_server(self._receive, path=str(path))
        try:
            path.chmod(0o600)
            async with server:
                yield
        finally:
            path.unlink(missing_ok=True)

    async def complete(self, ok: bool) -> None:
        reader, writer = self.requested.result()
        try:
            async with asyncio.timeout(3):
                writer.write(b"ok\n" if ok else b"failed\n")
                await writer.drain()
                await reader.read(1)
        except (OSError, TimeoutError):
            pass
        finally:
            writer.close()


async def request_reset(notify: Callable[[str], None]) -> None:
    if sys.platform == "win32" or not container_runtime():
        raise ConfigError("reset-runtime must run in the active Docker instance")
    try:
        async with asyncio.timeout(150):
            reader, writer = await asyncio.open_unix_connection(str(ROOT / _SOCKET))
            try:
                writer.write(_REQUEST)
                await writer.drain()
                success = await reader.readexactly(3) == b"ok\n"
                if not success:
                    raise ConfigError("Runtime reset failed")
                notify("运行目录已重置，容器将恢复待机")
            finally:
                writer.close()
                await writer.wait_closed()
    except (OSError, TimeoutError, asyncio.IncompleteReadError):
        raise ConfigError("Cannot confirm reset with the active Docker instance") from None


def reset_files(root: Path, engine_lock: Path, project: Path = Path("/app")) -> None:
    directories = [root / name for name in _DIRECTORIES]
    for path in [root, *directories]:
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or path.resolve() != path:
            raise ConfigError("Invalid private runtime directory")
        if sys.platform != "win32" and (info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700):
            raise ConfigError("Unexpected private runtime ownership or permissions")
    for profile in (root / "profiles").iterdir():
        if not profile.is_symlink() and profile.is_dir() and profile_busy(profile, check_marker=False):
            raise ConfigError("A browser profile is still active")
    moved: list[tuple[Path, Path]] = []
    quarantine = Path(tempfile.mkdtemp(prefix=".fwd-reset-", dir=root))
    seeding = False
    try:
        for path in directories:
            backup = quarantine / path.name
            backup.mkdir(mode=0o700)
            for entry in path.iterdir():
                if entry != engine_lock:
                    saved = backup / entry.name
                    entry.replace(saved)
                    moved.append((saved, entry))
        seeding = True
        subprocess.run(
            ["bash", str(project / "scripts/deploy.sh"), "--init-config", str(project), str(root / "config")],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except BaseException:
        if seeding:
            for name in (".env", "rules.yaml", "deployment.yaml"):
                (root / "config" / name).unlink(missing_ok=True)
        for saved, entry in reversed(moved):
            saved.replace(entry)
        shutil.rmtree(quarantine)
        raise
    shutil.rmtree(quarantine)
